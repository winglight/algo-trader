"""Browser verification of the first Local workbench slice, isolated API input."""
import json
import csv
import io
import os
from copy import deepcopy
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import sync_playwright


def test_visible_workbench_import_details_and_navigation():
    workspace = Path(__file__).resolve().parents[3]
    fixture = json.loads((workspace / "ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json").read_text())
    selection = fixture["selection"]
    spec = deepcopy(fixture["plan"]["spec"])
    target = dict(broker="IBKR", environment="PAPER", account_id="DU-FIXTURE", profile_id="fixture", expected_generation=1)
    output = Path(__file__).resolve().parents[1] / "test-results"
    output.mkdir(exist_ok=True)
    calls, errors = [], []
    reviewed = False
    accepted = False
    started = False
    closed = False
    basket_version = 1
    saved_draft = None
    confirmed_plan = None
    round_version = 1
    control_id = None
    delivery_result_reads = 0
    fee_allocated = False
    consent_version = 0
    consent_value = None
    limits_version=0
    limits_bp='8000'
    installed_pin=dict(template_id='pricing-fixture',version=1,kind='PRICING',content_hash='7'*64)
    round_pages={}
    price_layers = [dict(leg_id=leg["leg_id"], selected_source="A", effective_reference_price="4.23" if i == 0 else "2.93",
        a=dict(bid="4.20" if i == 0 else "2.93", ask="4.23" if i == 0 else "2.96", as_of="2026-10-08T12:00:00Z"),
        b=dict(model_price=None, reason_codes=["MODEL_NOT_CERTIFIED_FOR_ENTRY"])) for i, leg in enumerate(spec["legs"])]
    def workspace_facts(at, quotes):
        return dict(source_state='ORDERS' if started else 'NOT_STARTED',round_id='round-fixture' if started else None,
            round_state='CLOSED' if closed else 'OPEN_ACCEPTED' if started else None,round_no=1 if started else None,
            stage='archive' if closed else 'position' if started else 'waiting',
            archive=dict(checked_at=at,close_reason='USER_CLOSE',plan_version=1) if closed else None,
            next_action_at=None if closed else spec['exit_policy']['due_at'] if started else spec['entry_policy']['entry_deadline'],
            next_action_reason='本轮已完成；下一轮须重新开始' if closed else '必须退出' if started else '计划入场截止',observed_at=at,
            position=dict(positions=[dict(leg_id=leg['leg_id'],signed_contracts=0 if closed else 2*leg['ratio'],reserved_close_contracts=0,
                entry_average=None if closed else '2.4' if i==0 else '1.1',bid=quotes[i]['bid'],ask=quotes[i]['ask']) for i,leg in enumerate(spec['legs'])],
                matched_groups=0 if closed else 2,residual={},ownership_complete=True,ownership_as_of=at,quote_as_of=at,
                unrealized_gross_cash='0' if closed else '-12',realized_gross_cash='80' if closed else '0',round_net_cash='74.8' if closed else None,
                fees_cash='5.2' if closed else None,fees_final=closed,missing_fee_count=0 if closed else 2,quality_reasons=[]) if started else None,
            protection=dict(active=not closed,status='CLOSED' if closed else 'ARMED',effective_stop_value=None if closed else '1',retained_stop_value='1',highwater_value=None,
                quantities_agree=True,resource_version=7,lease_expires_at='2099-10-09T12:00:00Z') if started else None)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.getenv("CHROMIUM_EXECUTABLE", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"))
        page = browser.new_page(viewport={"width": 1440, "height": 950})
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/api/auth/refresh", lambda route: route.fulfill(json={"access_token": "isolated-ui-user", "expires_in": 300}))
        def download_list(kind, expected=None, path=None):
            with page.expect_download() as pending:
                page.get_by_role('button',name='导出当前日志 CSV' if kind=='audit' else '导出 CSV',exact=True).click()
            result = pending.value
            assert result.suggested_filename == 'options-'+kind+'.csv'
            exported = list(csv.DictReader(io.StringIO(Path(result.path()).read_text())))
            assert exported[0]['basket_id'] == 'basket-fixture'
            request = next(call for call in reversed(calls) if urlparse(call[1]).path.endswith((path or '/'+kind)+'/export'))
            search = parse_qs(urlparse(request[1]).query)
            assert request[0] == 'GET' and 'cursor' not in search and 'limit' not in search
            for key,value in (expected or {}).items():
                assert search[key] == [value]
        def route(request_route):
            nonlocal limits_version, limits_bp, reviewed, accepted, started, basket_version, saved_draft, confirmed_plan, round_version, control_id, fee_allocated, consent_version, consent_value, delivery_result_reads
            request = request_route.request
            calls.append((request.method, request.url, request.post_data_json))
            assert request.headers["authorization"] == "Bearer isolated-ui-user"
            path = request.url.split("/options-api/v1", 1)[1].split("?", 1)[0]
            if path == "/events":
                if request.headers.get("accept") == "text/event-stream":
                    request_route.fulfill(content_type="text/event-stream", body=": keepalive\n\n")
                    return
                payload = dict(items=[], next_cursor=0, projection_revision=0)
            elif path.endswith('/market/history'):
                assert parse_qs(urlparse(request.url).query)['plan_id'] == ['plan-fixture']
                bar_time=lambda index:(datetime(2026,10,8,13,30,tzinfo=timezone.utc)+timedelta(minutes=index)).isoformat().replace('+00:00','Z')
                payload = dict(bars=[dict(canonical_id=leg['contract']['contract_id'],time=bar_time(index),
                    open=str(Decimal('4.11' if i == 0 else '2.91')+Decimal('.02')*index),
                    high=str(Decimal('4.24' if i == 0 else '2.98')+Decimal('.02')*index),
                    low=str(Decimal('4.10' if i == 0 else '2.90')+Decimal('.02')*index),
                    close=str(Decimal('4.20' if i == 0 else '2.93')+Decimal('.02')*index), volume=10)
                    for i,leg in enumerate(spec['legs']) for index in range(6)],
                    underlying=dict(bars=[dict(time=bar_time(index),open=str(Decimal('600.10')+Decimal('.03')*index),
                        high=str(Decimal('600.25')+Decimal('.03')*index),low=str(Decimal('600.05')+Decimal('.03')*index),
                        close=str(Decimal('600.20')+Decimal('.03')*index),volume='1000') for index in range(6)],source="IBKR:native_stock_market",coverage="PARTIAL"),
                    underlying_error=None, next_cursor=None, source="ISOLATED_FIXTURE:provider_native", coverage="PARTIAL", acquisition_complete=True,
                    time_from="2026-10-08T04:00:00Z",time_to="2026-10-09T04:00:00Z")
            elif path.endswith('/workspace'):
                assert parse_qs(urlparse(request.url).query)['plan_id']==['plan-fixture']
                payload=workspace_facts('2026-10-08T13:30:05Z',[dict(bid='4.2',ask='4.23'),dict(bid='2.93',ask='2.96')])
            elif path.endswith('/market/events'):
                frames=[]
                for index in range(6):
                    at=(datetime(2026,10,8,13,30,tzinfo=timezone.utc)+timedelta(seconds=index)).isoformat().replace('+00:00','Z')
                    quotes=[dict(contract_id=leg['contract']['contract_id'],
                        bid=str(Decimal('4.20' if i == 0 else '2.93')+Decimal('.02' if i == 0 else '.01')*index),
                        ask=str(Decimal('4.23' if i == 0 else '2.96')+Decimal('.02' if i == 0 else '.01')*index),
                        as_of=at,quality="EXECUTABLE") for i,leg in enumerate(spec['legs'])]
                    frame=dict(plan_id="plan-fixture",quotes=quotes,feed="OPRA",observed_at=at,
                        quote_as_of=at,net_liquidation=str(Decimal('1.24')+Decimal('.01')*index),quality_reasons=[],warnings=[],display_only=True,
                        underlying_quote=dict(bid=str(Decimal('600.10')+Decimal('.01')*index),ask=str(Decimal('600.12')+Decimal('.01')*index),
                            last=str(Decimal('600.11')+Decimal('.01')*index),as_of=at,source="IBKR:native_stock_market"),underlying_status="OBSERVED")
                    frame['workspace']=workspace_facts(at,quotes)
                    frames.append(f'id: {index+1}\nevent: market_quote\ndata: '+json.dumps(frame)+'\n\n')
                request_route.fulfill(content_type="text/event-stream",body=''.join(frames))
                return
            elif path == "/imports" and request.method == "POST":
                assert request.headers["idempotency-key"] and request.post_data_json["context"] is None
                payload = dict(import_id="received", status="RECEIVED")
            elif path == "/execution-context":
                payload = dict(execution_target=target)
            elif path == "/imports/received/review":
                assert request.post_data_json == dict(context=target, expected_version=1)
                reviewed = True
                payload = dict(status="REVIEW_PENDING")
            elif path == "/imports/received/accept":
                assert request.post_data_json["item_ids"] == [selection["selection_id"]]
                assert request.post_data_json["review_hash"] == "b"*64
                accepted = True
                payload = dict(results=[dict(basket_id="basket-fixture", status="ACCEPTED_AS_DRAFT")])
            elif path == "/imports":
                payload = dict(items=[dict(import_id="received", status="REVIEWED", resource_version=2,
                    created_at="2026-10-08T12:00:00Z")], next_cursor=None)
            elif path == "/imports/received":
                payload = dict(import_id="received", resource_version=2 if reviewed else 1, context=target if reviewed else None, status="ACCEPTED" if accepted else "REVIEWED" if reviewed else "RECEIVED", bundle=dict(iss="Fixture Studio", environment="PAPER",
                    payload_hash="a"*64, exp=1791547200, selections=[selection]), reasons=[], review=dict(review_version=2, review_hash="b"*64,
                    expires_at="2099-10-09T12:00:00Z", items=[dict(selection_id=selection["selection_id"], status="REVIEWED", reason_codes=[], bindings=[])]) if reviewed else None)
            elif path == "/baskets":
                payload = dict(items=[dict(basket_id="basket-fixture", underlying="SPY", status="DRAFT", resource_version=1,
                    execution_target=target, created_at="2026-10-08T12:00:00Z")], next_cursor=None)
            elif path == '/consent':
                if request.method == 'POST':
                    body=request.post_data_json
                    assert request.headers['idempotency-key'] and body['expected_version'] == consent_version
                    assert body['scopes'] == (['ROUND_FACTS','FEES'] if body['enabled'] else [])
                    consent_version += 1
                    consent_value=dict(enabled=body['enabled'],scopes=body['scopes'],revision=consent_version)
                    payload=dict(status='SUCCEEDED',resource_version=consent_version)
                else:
                    payload=dict(resource_version=consent_version,consent=consent_value,delivery_ack=None,last_error=None,pending_count=0,
                        pairing=dict(instance_id='fixture-local-instance',environment='PAPER',connection_status='NOT_PROBED'),as_of='2026-10-08T12:00:00Z')
            elif path == '/research/batches/export':
                request_route.fulfill(content_type='text/csv',body='report_as_of,basket_id\n2026-10-08T12:00:00Z,basket-fixture\n')
                return
            elif path in ('/research/batches','/research/batches/research-fixture'):
                metadata=dict(batch_id='research-fixture',round_id='round-fixture',revision=1,consent_revision=1,state='ACKED',last_error=None,created_at='2026-10-08T12:00:00Z')
                payload=dict(items=[metadata],next_cursor=None,as_of='2026-10-08T12:00:00Z',environment='PAPER') if path=='/research/batches' else dict(
                    **metadata,batch=dict(batch_id='research-fixture',events=[dict(sample=dict(round_id='round-fixture'))]),
                    ack=dict(batch_id='research-fixture',results=[dict(status='ACCEPTED',accepted_revision=1)]))
            elif path == '/accounts/current/limits':
                if request.method=='POST':
                    assert request.headers['idempotency-key']
                    assert request.post_data_json==dict(context=target,expected_version=limits_version,max_open_risk_cash='5000',bp_limit_cash='6000')
                    limits_version+=1
                    limits_bp='6000'
                payload=dict(context=target,can_edit=True,configured=limits_version>0,resource_version=limits_version,
                    max_open_risk_cash='5000',bp_limit_cash=limits_bp,server_max_open_risk_cash='8000',server_bp_limit_cash='8000',
                    open_risk_cash='0',claimed_risk_cash='0',claimed_bp_cash='0',updated_by=None,updated_at=None,as_of='2026-10-09T06:00:00Z')
            elif path == '/accounts/current':
                payload=dict(execution_target=target,as_of='2026-10-08T12:00:00Z',entry_authorized=False,feed='OPRA',
                    account=dict(state='CURRENT',observed_at='2026-10-08T12:00:00Z',expires_at='2026-10-08T12:00:30Z',error_code=None,
                        evidence=dict(approval_status='ALLOWED',approval_level='fixture',trading_entitlement='ALLOWED',data_entitlement='ALLOWED',
                            lifecycle_support='SUPPORTED',bp_semantics='OPTIONS_BUYING_POWER')),
                    adapter=dict(state='CURRENT',observed_at='2026-10-08T12:00:00Z',expires_at='2026-10-08T12:00:30Z',error_code=None,
                        evidence=dict(adapter_id='ibkr_paper',adapter_version='fixture-1',revision='read-1',feeds=['OPRA'],quotes=dict(status='IMPLEMENTED'))),
                    structures=[dict(structure='CALL_DEBIT_VERTICAL',route='NATIVE',status='IMPLEMENTED',max_legs=2,max_ratio=1,net_tick='0.01',
                        native_combo=True,capability_ready=False,reason_codes=['CAPABILITY_NOT_CERTIFIED'])])
            elif path == '/templates/installed':
                payload=dict(items=[dict(template_id='T01',version=1,kind='PRICING',content_hash='e'*64,name='报价边界定价',algorithm='quote-boundary/1',
                    source='LOCAL_RELEASE',status='INSTALLED',references=dict(confirmed_versions=1,current_baskets=1)),dict(**installed_pin,name='已安装报价规则',algorithm='quote-boundary/1',source='SIGNED_PACKAGE',status='INSTALLED',certification='RESEARCH_ONLY',references=dict(confirmed_versions=0,current_baskets=0))],as_of='2026-10-08T12:00:00Z')
            elif path == '/templates/installed/T01/1':
                payload=dict(template_id='T01',version=1,kind='PRICING',content_hash='e'*64,name='报价边界定价',definition=dict(algorithm='quote-boundary/1'),
                    required_inputs=['EXECUTABLE_BID_ASK','NATIVE_NET_TICK'],changes_confirmed_plans=False)
            elif path in ('/baskets/export','/rounds/export','/calendar/export','/audit/export'):
                request_route.fulfill(content_type='text/csv',body='report_as_of,basket_id\n2026-10-08T12:00:00Z,basket-fixture\n')
                return
            elif path == '/performance/export':
                request_route.fulfill(content_type='text/csv',body='report_as_of,environment,round_id\n2026-10-08T12:00:00Z,PAPER,round-fixture\n')
                return
            elif path == '/performance':
                search = parse_qs(urlparse(request.url).query)
                view = search.get('view',['templates'])[0]
                summary = dict(closed_rounds=1,known_net_rounds=1,winning_rounds=1,net_pnl='74.8',gross_pnl='80',fees_cash='5.2',
                    provisional_rounds=0,average_net='74.8',profit_factor=None,max_round_loss='0',average_holding_minutes='15',overnight_rounds=0,manual_rounds=1)
                item = dict(template_id='T01',template_version=1,kind='PRICING',**summary) if view=='templates' else dict(closed_ny_date='2026-10-08',**summary) if view=='days' else dict(
                    round_id='round-fixture',basket_id='basket-fixture',round_no=1,plan_version=1,underlying='SPY',execution_target=target,
                    state='CLOSED',realized=True,projection_current=True,closed_ny_date='2026-10-08',entry_cashflow='-260',exit_cashflow='340',
                    option_exit_cashflow='340',lifecycle_cashflow='0',delivery_exit_cashflow='0',stock_fill_count=0,closed_stock_shares=0,
                    net_pnl='74.8',fees_cash='5.2',fees_status='FINAL',source_as_of='2026-10-08T12:00:00Z',opened_at='2026-10-08T13:30:00Z',closed_at='2026-10-08T13:45:00Z',overnight=False,template_pins=[dict(template_id='T01',version=1)])
                payload = dict(items=[item],next_cursor=None,as_of='2026-10-08T12:00:00Z',summary=summary,view=view,
                    pending_projection_rounds=0,source_error_rounds=0,environment='PAPER',filters={key:values[0] for key,values in search.items()})
            elif path == '/operations/diagnostics':
                search=parse_qs(urlparse(request.url).query)
                assert search.get('round_id', ['round-fixture'])[0] == 'round-fixture'
                payload=dict(schema='option.local-diagnostics/v1',scope='ROUND' if search.get('round_id') else 'USER',
                    observation_basis='LOCAL_RETAINED_FACTS_AND_CURRENT_PROCESS',rounds=[dict(round_ref='a'*64,state='CLOSED')],
                    coverage=dict(round_limit=50,more_rounds=False,audit_limit=50,more_audit=False))
            elif path == "/operations/health":
                assert parse_qs(urlparse(request.url).query).get('include_rounds') == ['false']
                payload = dict(as_of="2026-10-08T12:00:00Z", database_status="READABLE", workers=dict(
                    trading=dict(state="DISABLED", last_cycle_at=None, last_error=None), exchange=dict(state="DISABLED", last_cycle_at=None, last_error=None)),
                    dependencies=[dict(name="Risk / Guardian", status="CONFIGURED", connection_status="NOT_PROBED")],
                    controls=dict(pending_count=1, oldest_pending_at="2026-10-08T11:59:00Z"), research_consent=None,
                    research_outbox=[dict(state="PENDING", count=2, oldest_at="2026-10-08T11:58:00Z")], round_states=dict(OPEN_ACCEPTED=1),
                    rounds=None)
            elif path in ("/audit", "/audit/21"):
                query=parse_qs(urlparse(request.url).query)
                if path == "/audit" and 'basket_id' in query and query.get('limit') == ['20']:
                    assert query['basket_id']==['basket-fixture'] and query['limit']==['20']
                    payload=dict(items=[dict(sequence=21,event_id='confirm-event',event_type='command.confirm',
                        event_time='2026-10-08T12:00:00Z',aggregate_type='LocalBasket',aggregate_id='basket-fixture',aggregate_version=4,
                        execution_target=target)],next_cursor=None,as_of='2026-10-08T12:00:00Z')
                    request_route.fulfill(content_type='application/json',body=json.dumps(payload))
                    return
                event = dict(event_id="audit-fixture", event_type="round.state", event_time="2026-10-08T12:00:00Z", aggregate_type="ExecutionRound",
                    aggregate_id="round-fixture", aggregate_version=2, execution_target=target)
                summary = dict(sequence=21, **event, basket_id='basket-fixture', round_id='round-fixture', round_no=1,
                    basket_name='SPY · 看涨借记价差', strategy_template_id=selection['structure'], strategy_template_name='看涨借记价差',
                    severity='ERROR', category='trading', event_label='交易轮次状态更新', status='OPEN_ACCEPTED',
                    status_label='开仓已受理', summary='暂时无法读取或推进开仓状态', trade_date=spec['entry_policy']['trade_date'])
                if path == '/audit':
                    assert query.get('limit') == ['10']
                    payload = dict(items=[summary], next_cursor=None, as_of='2026-10-08T12:00:00Z',
                        filter_options=dict(baskets=[dict(id='basket-fixture',name=summary['basket_name'])],
                            strategy_templates=[dict(id=selection['structure'],name='看涨借记价差')]))
                else:
                    payload = dict(sequence=21, summary=summary,
                        event={**event, 'producer':'options-service', 'causation_command_id':'start-fixture', 'payload_hash':'3'*64,
                            'payload':dict(state='OPEN_ACCEPTED',reasons=['LOCAL_OPENING_UNAVAILABLE'])},
                        diagnostics=dict(reasons=[dict(code='LOCAL_OPENING_UNAVAILABLE',label='暂时无法读取或推进开仓状态')],
                            stack_available=True,stack_traces=[dict(label='日志发生时',stack='Traceback (most recent call last):\n  File "fixture.runtime", line 21, in reconcile\nRuntimeError')]),
                        calendar=dict(trade_date=spec['entry_policy']['trade_date'],entry_deadline=spec['entry_policy']['entry_deadline'],
                            exit_due=spec['exit_policy']['due_at'],overnight='DENY',expiry_dates=[spec['legs'][0]['contract']['expiry']]))
            elif path == "/calendar":
                common = dict(basket_id="basket-fixture", round_id="round-fixture", execution_target=target,
                    underlying="SPY", status="RUNNING", plan_version=1, source="ROUND", overnight="DENY",
                    trade_date=spec["entry_policy"]["trade_date"], expiry_date=spec["legs"][0]["contract"]["expiry"])
                items = [{**common, "event_id": "action-fixture", "kind": "EXIT_DUE", "label": "必须退出", "at": spec["exit_policy"]["due_at"]},
                    {**common, "event_id": "expiry-fixture", "kind": "EXPIRY", "label": "合约到期日", "at": None}]
                kind = parse_qs(urlparse(request.url).query).get("kind", [None])[0]
                payload = dict(items=[item for item in items if not kind or (item["kind"] == "EXPIRY") == (kind == "EXPIRY")],
                    next_cursor=None, as_of="2026-10-08T12:00:00Z", projection_revision=0)
            elif path == "/baskets/basket-fixture/calendar":
                trade_date = parse_qs(urlparse(request.url).query).get("trade_date", [spec["entry_policy"]["trade_date"]])[0]
                payload = dict(basket_id="basket-fixture", round_id="round-fixture", execution_target=target, plan_version=1, source="ROUND",
                    policy=spec["exit_policy"] | dict(entry_deadline=spec["entry_policy"]["entry_deadline"]),
                    evidence=dict(query=dict(context=target, legs=spec["legs"], trade_date=trade_date), capability_status="UNKNOWN",
                        entry_deadline=None, due_at=None, expires_at="2026-10-08T12:01:00Z", reason_codes=["BROKER_RULE_NOT_CERTIFIED"],
                        calendar=dict(trade_date=trade_date, timezone="America/New_York", observed_at="2026-10-08T12:00:00Z", revision="fixture", sources=[],
                            sessions=[dict(canonical_id=leg["contract"]["contract_id"], is_trading_day=True,
                                session_open_at=trade_date+"T13:30:00Z", session_close_at=trade_date+"T20:00:00Z",
                                broker_entry_cutoff_at=None, broker_close_cutoff_at=None, exercise_cutoff_at=None, reason_codes=[])
                                for leg in spec["legs"]])))
            elif path == "/baskets/basket-fixture":
                payload = dict(basket_id="basket-fixture", status="READY" if closed else "RUNNING" if started else "READY" if confirmed_plan else "DRAFT", execution_target=target,
                    resource_version=basket_version, plan=confirmed_plan, draft=saved_draft, origin=dict(selection=selection),
                    plan_reference_snapshot=dict(plan_id='plan-fixture',basket_id='basket-fixture',plan_version=1,spec_hash='d'*64,
                        legs=[dict(leg_id=leg['leg_id'],selected_source='A',entry_reference_price=layer['effective_reference_price'],
                            quote_as_of=layer['a']['as_of']) for leg,layer in zip(spec['legs'],price_layers)]) if confirmed_plan else None,
                    start_request=dict(expected_version=basket_version, execution_target=target, trade_date=spec["entry_policy"]["trade_date"], plan_hash="d"*64))
            elif path == "/baskets/basket-fixture/preferences":
                assert "spec" not in request.post_data_json
                assert request.post_data_json["price_inputs"][0]["selected_source"] == "A"
                basket_version += 1
                saved_draft = {**request.post_data_json, "spec": spec}
                payload = saved_draft
            elif path == '/baskets/basket-fixture/templates/apply':
                assert request.post_data_json==dict(expected_version=basket_version,pin=installed_pin,parameters={})
                basket_version+=1
                saved_draft['spec']['template_pins']=[installed_pin]
                payload=saved_draft
            elif path == '/templates/install':
                assert request.headers['idempotency-key'] and request.post_data_json==dict(envelope=dict(jws='isolated-template-file'))
                payload=dict(**installed_pin,status='INSTALLED',certification='RESEARCH_ONLY',changes_confirmed_plans=False)
            elif path == "/baskets/basket-fixture/proposals":
                assert request.post_data_json["expected_version"] == basket_version
                payload = dict(resource_id="proposal-fixture", status="SUCCEEDED")
            elif path == "/proposals/proposal-fixture":
                payload = dict(proposal_id="proposal-fixture", proposal_hash="c"*64, valuation_at="2026-10-08T12:00:00Z", target_at=selection["target_at"],
                    price_layers=price_layers, variants=[dict(variant_id="T01", available=True, entry_signed_limit="1.5", expiry_risk_cash=dict(max_loss_cash="305.2"), reason_codes=[])]
                    + [dict(variant_id=kind, available=False, research_only=True, entry_signed_limit=None,
                            expiry_risk_cash=None, reason_codes=["MODEL_NOT_CERTIFIED_FOR_ENTRY", "IV_INPUT_UNAVAILABLE"])
                       for kind in ("T03", "T05")])
            elif path == "/baskets/basket-fixture/proposals/proposal-fixture/adopt":
                assert request.post_data_json["variant_id"] == "T01"
                saved_draft["price_layers"] = price_layers
                basket_version += 1
                payload = saved_draft
            elif path == "/baskets/basket-fixture/plans/preview":
                assert request.post_data_json["expected_version"] == basket_version
                payload = dict(review_id="e"*64, review_hash="f"*64, decision=dict(allowed=True, reasons=[], evidence=dict(
                    expires_at="2099-10-08T12:00:00Z", metrics=dict(entry_cashflow="-300", max_loss_cash="305.2", required_cash="320", required_buying_power="320", total_fee_bound_cash="5.2"))))
            elif path == "/baskets/basket-fixture/plans/confirm":
                assert request.post_data_json["review_hash"] == "f"*64
                assert not any(call[1].endswith("/start") for call in calls)
                basket_version += 1
                confirmed_plan = dict(plan_id="plan-fixture", version=1, spec=spec, content_hash="d"*64)
                payload = confirmed_plan
            elif path == "/baskets/basket-fixture/start":
                assert request.post_data_json["plan_hash"] == "d"*64
                assert request.post_data_json["expected_version"] == basket_version
                started = True
                payload = dict(round_id="round-fixture", state="PREPARING", resource_version=basket_version + 1)
            elif path == "/baskets/basket-fixture/fees/pending":
                payload = dict(fees=[] if fee_allocated else [dict(cursor=1, fee_key="1"*64, fee_hash="2"*64,
                    fee=dict(fee_cash="0.12", source="IB_ACCOUNT", fee_subtype="ORF", currency="USD", effective_date="2026-10-08",
                        activity_id="fee-fixture", raw_ref="retained-fixture", broker_execution_id=None))], next_cursor=1, has_more=False)
            elif path == "/baskets/basket-fixture/fees/allocate":
                assert request.headers["idempotency-key"]
                assert request.post_data_json == dict(fee_key="1"*64, fee_hash="2"*64, fill_id="fill-fixture", expected_fee_revision=0,
                    reason="核对原生账单与本笔成交")
                fee_allocated = True
                payload = dict(revision=dict(fill_id="fill-fixture", revision=1, fee_cash="0.12", status="PROVISIONAL"))
            elif path == '/rounds/round-fixture/execution/groups/open-fixture/identity':
                payload = dict(group_id='open-fixture', client_order_ref='atiopt_fixture',
                    as_of='2026-10-08T12:00:00Z', links=[dict(broker_order_id='native-parent-17',leg_id=None,receipt_id='receipt-parent'),
                        dict(broker_order_id='native-leg-18',leg_id='leg-fixture',receipt_id='receipt-leg')])
            elif path in ("/rounds/round-fixture/execution","/rounds/round-fixture/execution/export"):
                query = parse_qs(urlparse(request.url).query)
                kind = query["kind"][0]
                fixtures = dict(groups=[dict(group_id="open-fixture", intent_id="intent-fixture", command_id="command-fixture", action="OPEN",
                    status="SUBMISSION_UNKNOWN", groups=2, signed_limit="1.3", resource_version=3, progress_reasons=["BROKER_QUERY_REQUIRED"],
                    legs=[dict(contract_id=spec['legs'][0]['contract']['contract_id'],side='BUY',planned_contracts=2,filled_contracts=1,remaining_contracts=1)])],
                    fills=[dict(fill_id="fill-fixture", broker_execution_id="native-execution-fixture", order_group_id="open-fixture",
                        contract_id=spec["legs"][0]["contract"]["contract_id"], side="BUY", contracts=1, price="4.123456789012", multiplier=100,
                        effective_at="2026-10-08T12:00:00Z", source="IBKR", revision=1, is_bust=False, fee_cash=None, fee_status=None)],
                    lots=[dict(lot_id="lot-fixture", contract_id=spec["legs"][0]["contract"]["contract_id"], signed_remaining_contracts=1, reserved_close_contracts=0)])
                payload = dict(round_id="round-fixture", basket_id="basket-fixture", kind=kind, items=fixtures[kind], next_cursor=None, source_state="ORDERS",
                    reconciliation=dict(complete=False, as_of="2026-10-08T12:00:00Z", quality_reasons=["ORDER_STATE_UNRESOLVED"]))
                if path.endswith('/export'):
                    content=io.StringIO();writer=csv.DictWriter(content,fieldnames=['report_as_of','basket_id']+list(fixtures[kind][0]))
                    writer.writeheader()
                    for item in fixtures[kind]:
                        writer.writerow(dict(report_as_of='2026-10-08T12:00:00Z',basket_id='basket-fixture',
                            **{name:json.dumps(value) if isinstance(value,(dict,list)) else value for name,value in item.items()}))
                    request_route.fulfill(content_type='text/csv',body=content.getvalue())
                    return
            elif path in ('/rounds/round-fixture/reconciliation/export','/rounds/round-fixture/lifecycle/export','/rounds/round-fixture/delivery-lots/export'):
                original=round_pages[path.removesuffix('/export')]
                fields=list(dict.fromkeys(name for item in original['items'] for name in item))
                content=io.StringIO();writer=csv.DictWriter(content,fieldnames=['report_as_of','basket_id']+fields)
                writer.writeheader()
                for item in original['items']:
                    writer.writerow(dict(report_as_of='2026-10-08T12:00:00Z',basket_id='basket-fixture',
                        **{name:json.dumps(value) if isinstance(value,(dict,list)) else value for name,value in item.items()}))
                request_route.fulfill(content_type='text/csv',body=content.getvalue())
                return
            elif path == '/rounds/round-fixture/reconciliation':
                payload=dict(round_id='round-fixture',basket_id='basket-fixture',kind='reconciliation',source_state='ORDERS',next_cursor=None,
                    reconciliation=dict(as_of='2026-10-08T12:00:00Z',complete=False,quality_reasons=['POSITION_MISMATCH']),
                    evidence_sources=dict(orders=dict(as_of='2026-10-08T12:00:00Z',financial_sequence=12),
                        guardian=dict(state='RECONCILE_REQUIRED',version=7,last_evaluated_at='2026-10-08T11:59:59Z',lease_expires_at='2026-10-08T12:00:15Z'),
                        account=dict(as_of='2026-10-08T11:59:58Z',recorded_at='2026-10-08T11:59:59Z')),
                    items=[dict(kind='POSITION_DIFF',source='Account',identity=spec['legs'][0]['contract']['contract_id'],reasons=['POSITION_MISMATCH'],
                        facts=dict(round_signed_contracts=1,broker_signed_contracts=2,account_owned_signed_contracts=1,unallocated_signed_contracts=1)),
                        dict(kind='UNALLOCATED_LIFECYCLE',source='Account',identity=spec['legs'][0]['contract']['contract_id'],reasons=['LIFECYCLE_OWNERSHIP_REQUIRED'],
                            facts=dict(kind='ASSIGNMENT',revision=1,effective_date='2026-10-08',event_ref='8'*64))])
            elif path == '/rounds/round-fixture/delivery-lots':
                payload=dict(kind='deliveries',source_state='LIFECYCLE_ALLOCATION',as_of='2026-10-08T12:00:00Z',next_cursor=None,
                    execution_target=target,resource_version=round_version,
                    items=[dict(lot_id='delivery-active-lot',delivery_event_id='delivery-active-event',event_ref='delivery-active-revision',revision=2,
                        source_option_lot_id='lot-fixture',contract_id=spec['legs'][0]['contract']['contract_id'],underlying='SPY',
                        closed_shares=0,reserved_close_shares=0,signed_remaining_shares=-200,available_shares=200,
                        signed_delivered_shares=-200,cash_delta='120000.246913578024',effective_at=None,effective_date='2026-10-08',
                        source='IB_ACCOUNT',allocated_at='2026-10-08T12:00:00Z',financial_sequence=11)])
            elif path == '/rounds/round-fixture/delivery-close':
                assert request.method=='POST' and request.headers['idempotency-key']
                assert request.post_data_json==dict(context=target,expected_version=round_version,lot_id='delivery-active-lot',
                    event_ref='delivery-active-revision',quantity=100,limit_price='20',reason='核对原交割 Lot 后买回股票')
                round_version+=1
                control_id='control-delivery'
                payload=dict(resource_id=control_id,status='ACCEPTED')
            elif path == '/rounds/round-fixture/lifecycle-review':
                assert parse_qs(urlparse(request.url).query)['event_ref']==['8'*64]
                payload=dict(round_id='round-fixture',basket_id='basket-fixture',context=target,resource_version=round_version,review_hash='9'*64,
                    event=dict(event_ref='8'*64,kind='ASSIGNMENT',revision=1,correction_of_revision=None,contract_id=spec['legs'][0]['contract']['contract_id'],
                        signed_option_contracts_delta=1,delivered_shares=-100,cash_delta='60000.123456789012',currency='USD',effective_at=None,effective_date='2026-10-08'),
                    previous_event_ref=None,previous_attributions=[],can_allocate=True,reasons=[],account_as_of='2026-10-08T12:00:00Z',observed_at='2026-10-08T12:00:01Z',
                    lots=[dict(lot_id='lot-fixture',basket_id='basket-fixture',round_id='round-fixture',signed_remaining_contracts=-2,reserved_close_contracts=0,available_contracts=2)])
            elif path == '/rounds/round-fixture/lifecycle-review/allocate':
                body=request.post_data_json
                assert request.headers['idempotency-key'] and body==dict(context=target,expected_version=round_version,event_ref='8'*64,previous_event_ref=None,
                    review_hash='9'*64,allocations=[dict(lot_id='lot-fixture',contracts=1)],reason='核对指派活动与原成交归属')
                round_version+=1
                control_id='control-lifecycle'
                payload=dict(resource_id=control_id,status='ACCEPTED')
            elif path in ('/rounds/round-fixture/lifecycle','/rounds/round-fixture/lifecycle/9','/rounds/round-fixture/lifecycle/10'):
                receipt=dict(sequence=9,event_ref='lifecycle-fixture',kind='ASSIGNMENT',source='IB_ACCOUNT',revision=1,correction_of_revision=None,
                    contract_id=spec['legs'][0]['contract']['contract_id'],effective_at=None,effective_date='2026-10-08',allocated_at='2026-10-08T12:00:00Z',
                    disposition='REVIEW_ONLY',review_required=True,signed_option_contracts_delta=1,delivered_shares=-100,cash_delta='60000.123456789012')
                reversal={**receipt,'sequence':10,'event_ref':'lifecycle-reversed','revision':2,'correction_of_revision':1,
                    'review_required':False,'signed_option_contracts_delta':0,'delivered_shares':0,'cash_delta':'0','reversed':True}
                payload=dict(kind='lifecycle',items=[receipt,reversal],next_cursor=None,source_state='LIFECYCLE_ARCHIVE') if path.endswith('/lifecycle') else dict(
                    receipt={**receipt,'attributions':[dict(lot_id='lot-fixture',round_id='round-fixture',basket_id='basket-fixture',
                        contract_id=receipt['contract_id'],signed_option_contracts_delta=1,delivered_shares=-100,cash_delta=receipt['cash_delta'])]})
                if path.endswith('/10'):
                    payload=dict(receipt={**reversal,'attributions':[],'affected_lots':[dict(lot_id='lot-fixture',round_id='round-fixture',
                        basket_id='basket-fixture',contract_id=receipt['contract_id'])]})
            elif path == "/rounds/round-fixture/control-context":
                common = dict(context=target, expected_version=round_version)
                payload = dict(round_id="round-fixture", resource_version=round_version, state="ARMED", control_context=dict(
                    requests=dict(cancel=common, close={**common, "expected_protection_version": 7}, tighten={**common, "expected_protection_version": 7}),
                    reprice_groups=[dict(group_id="open-fixture", action="OPEN", signed_limit="1.3", request={**common,
                        "group_id": "open-fixture", "expected_group_version": 9, "quote_snapshot_hash": "a"*64})],
                    writer_available=True, protection_version=7, effective_stop_value="0.8", observed_at="2026-10-08T12:00:00Z"))
            elif path == "/rounds/round-fixture/writer":
                payload = dict(takeover_allowed=True, server_time="2026-10-08T12:00:00Z", lease=dict(
                    guardian_instance_id="guardian-fixture", expires_at="2026-10-08T11:59:59Z"), emergency=None,
                    control_request=dict(context=target, expected_version=round_version, expected_writer_version=11))
            elif path.startswith("/controls/"):
                assert path == "/controls/" + control_id
                payload = dict(control_id=control_id, phase="SUCCEEDED", reasons=[])
                if control_id=='control-lifecycle':
                    payload['result']=dict(event=dict(kind='ASSIGNMENT',revision=1),review_required=True,attributions=[dict(lot_id='lot-fixture',delivered_shares=-100)])
                elif control_id=='control-delivery':
                    delivery_result_reads+=1
                    done=delivery_result_reads>1
                    payload.update(phase='SUCCEEDED' if done else 'OBSERVING',result=dict(order_id=42,
                        phase='SETTLED' if done else 'ACKNOWLEDGED',closed_shares=100 if done else 0,reserved_shares=0 if done else 100))
            elif path.startswith("/rounds/round-fixture/") and request.method == "POST":
                body = request.post_data_json
                assert body["expected_version"] == round_version and body["context"] == target and body["reason"]
                operation = path.rsplit("/", 1)[1]
                if operation == "tighten":
                    assert body["expected_protection_version"] == 7 and body["new_stop_value"] == "0.9"
                elif operation == "reprice":
                    assert body["expected_group_version"] == 9 and body["quote_snapshot_hash"] == "a"*64
                    assert body["group_id"] == "open-fixture" and body["new_signed_limit"] == "1.4"
                elif operation == "close":
                    assert body["expected_protection_version"] == 7 and body["requested_groups"] == 1
                else:
                    assert operation == "emergency-close" and body["confirmed"] is True and body["expected_writer_version"] == 11
                round_version += 1
                control_id = "control-" + operation
                payload = dict(resource_id=control_id, status="ACCEPTED")
            elif path == "/rounds/round-fixture":
                payload = dict(round_id="round-fixture", basket_id="basket-fixture", resource_version=1, round_no=1, state="OPEN_ACCEPTED", entry_request=dict(context=target, spec=spec))
            elif path == "/rounds":
                payload = dict(items=[dict(round_id="round-fixture", basket_id="basket-fixture", state="OPEN_ACCEPTED", plan_version=1,
                    round_no=1, execution_target=target, underlying="SPY", created_at="2026-10-08T12:00:00Z")], next_cursor=None)
            else:
                raise AssertionError("Unexpected hidden/detail request: " + path)
            if path in ('/rounds/round-fixture/reconciliation','/rounds/round-fixture/lifecycle','/rounds/round-fixture/delivery-lots'):
                round_pages[path]=payload
            request_route.fulfill(content_type="application/json", body=json.dumps(payload))
        page.route("**/options-api/v1/**", route)
        page.goto(os.getenv("ATI_OPTIONS_UI_TEST_URL", "http://127.0.0.1:24175") + "/options/inbox")
        page.get_by_role("button", name="查看", exact=True).wait_for()
        assert not any("/imports/received" in call[1] or "/baskets" in call[1] or "/rounds" in call[1] for call in calls)
        page.get_by_role("button", name="查看", exact=True).click()
        page.get_by_role("heading", name="方案来源与复核").wait_for()
        assert page.locator("#detail").inner_text().find(selection["legs"][0]["contract"]["strike"]) >= 0
        assert "a"*64 in page.locator("#detail").inner_text()
        page.get_by_role("button", name="读取当前已连接账户").click()
        page.get_by_role("button", name="复核此账户").click()
        page.get_by_role("button", name="接受选中方案").click()
        page.get_by_role("link", name="打开交易草案 basket-fixture").wait_for()
        page.get_by_role("link", name="交易组合", exact=True).click()
        page.get_by_role("button", name="查看", exact=True).wait_for()
        assert not any('/baskets/export' in call[1] for call in calls)
        download_list('baskets')
        assert not any("/baskets/basket-fixture" in call[1] or "/rounds" in call[1] for call in calls)
        page.get_by_role("button", name="查看", exact=True).click()
        page.locator("#detail .workspace-title .context").wait_for()
        assert "DU-FIXTURE" in page.locator("#detail").inner_text()
        page.get_by_role("button", name="编辑下一版交易计划").click()
        for policy in ("entry_policy", "order_policy", "risk_policy", "exit_policy"):
            for key, value in spec[policy].items():
                control = page.locator(f'#preferences [name="{policy}.{key}"]')
                if not control.count():
                    continue
                if isinstance(value, bool):
                    control.set_checked(value)
                elif control.evaluate("element => element.tagName") == "SELECT":
                    control.select_option(value)
                elif control.get_attribute("type") == "datetime-local":
                    local = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().replace(tzinfo=None).isoformat(timespec="seconds")
                    control.fill(local[:16])
                else:
                    control.fill("" if value is None else str(value))
        page.locator('#preferences [name="adverse_buffer"]').fill("0")
        page.locator('#preferences [name="total_fee_bound_cash"]').fill("5.2")
        assert not any("/proposals" in call[1] for call in calls)
        page.get_by_role("button", name="保存交易参数", exact=True).click()
        assert not any('/templates/installed' in call[1] for call in calls)
        page.get_by_role('button',name='选择已安装模板',exact=True).click()
        page.get_by_role('button',name='应用到草案',exact=True).wait_for()
        page.screenshot(path=str(output/'workbench-template-application.png'),full_page=True,animations='disabled')
        page.get_by_role('button',name='应用到草案',exact=True).click()
        page.get_by_text('模板已应用到草案。请重新生成方案并预检确认。',exact=True).wait_for()
        page.get_by_role("button", name="获取当前报价并生成方案").click()
        page.get_by_role('heading', name='T03 标的阈值 · 研究方案').wait_for()
        assert page.locator('[data-adopt="T03"]').is_disabled() and page.locator('[data-adopt="T05"]').is_disabled()
        assert page.locator('#proposal-results').get_by_text('模型尚未通过交易准入、缺少有完整来源的逐腿 IV',exact=True).count()==2
        page.locator('[data-adopt="T01"]').click()
        page.get_by_role("button", name="预检当前草案").click()
        page.get_by_role("button", name="确认此交易计划").wait_for()
        page.screenshot(path=str(output / "workbench-plan-review.png"), full_page=True)
        page.get_by_role("button", name="确认此交易计划").click()
        page.get_by_role("button", name="开始本次交易").wait_for()
        assert page.locator("#content").is_hidden()
        assert not page.locator(".technical-details").get_attribute("open")
        entry, summary = page.locator(".plan-entry-panel").bounding_box(), page.locator(".plan-summary").bounding_box()
        assert entry["x"] < summary["x"] and abs(entry["y"] - summary["y"]) < 2
        assert abs(entry["width"] / summary["width"] - 2) < 0.1
        assert page.locator(".plan-statusbar #start-plan").count() == 1
        assert page.locator(".plan-summary #start-plan").count() == 0
        assert not page.locator(".plan-editor").get_attribute("open")
        assert page.locator('.pagehead').is_hidden()
        assert page.locator('.workspace-pagehead').is_visible()
        assert page.locator('.workspace-stage-notice').bounding_box()['y'] < page.locator('.workspace-overview').bounding_box()['y']
        assert page.locator(".plan-legs").is_hidden()
        assert page.locator(".plan-schedule").is_visible()
        assert "开始时校验" in page.locator(".entry-checks").inner_text()
        assert "600 Call" in page.locator(".frozen-plan-legs").inner_text()
        assert page.locator(".plan-statusbar").bounding_box()["y"] < entry["y"]
        assert page.locator('.workspace-overview').bounding_box()['y'] < page.locator('.plan-statusbar').bounding_box()['y']
        assert page.locator('#workspace-market').bounding_box()['y'] > summary['y'] + summary['height']
        assert page.locator('#workspace-events').count() == 0
        assert page.locator('.workspace-chart').count() == len(spec['legs']) + 2
        assert [text.strip().splitlines()[0] for text in page.locator('.entry-reference').all_inner_texts()] == ['4.23','2.93']
        assert 'SL / TP 按下方组合净价执行' in page.locator('.plan-summary').inner_text()
        assert not any('/audit' in call[1] for call in calls)
        assert page.get_by_role('link', name='查看本组合操作事件 →').count() == 0
        assert not any('/market/history' in call[1] for call in calls)
        page.wait_for_function('document.querySelector("[data-workspace-health]").textContent !== "正在读取本轮状态"')
        assert any('/market/events' in call[1] for call in calls)
        page.locator('#workspace-market').scroll_into_view_if_needed()
        page.locator('.native-candle').first.wait_for()
        page.locator('#market-net svg').wait_for()
        assert '1.24' in page.locator('#market-net svg title').first.text_content()
        assert page.locator('#market-net [data-net-value]').inner_text() == '—'
        assert page.locator('.native-candle').count() == 6 * (len(spec['legs']) + 1)
        assert '600.10' in page.locator('#market-underlying [data-underlying-chart] svg .native-candle title').first.text_content()
        assert page.locator('#market-underlying svg').count() == 1
        assert page.locator('#market-underlying svg .quote-series').count() == 3
        assert page.locator('[data-underlying-summary]').inner_text() == '— / — / —'
        assert page.locator('[data-market-leg]').first.locator('svg').count() == 1
        assert page.locator('[data-market-leg]').first.locator('svg .quote-series').count() == 2
        assert '确认入场参考 4.23' in page.locator('[data-market-leg]').first.locator('svg').text_content()
        assert '部分覆盖' in page.locator('#market-window').inner_text()
        assert '连接已结束' in page.locator('#market-status').inner_text()
        assert page.locator('#workspace-events').count() == 0
        assert not any('/audit?basket_id=' in call[1] for call in calls)
        assert not any('/audit/21' in call[1] for call in calls)
        page.get_by_role('button', name='收起行情工作区 · 底层 / 组合', exact=True).click()
        assert page.locator('#workspace-market .workspace-pane-body').is_hidden()
        page.get_by_role('button', name='展开行情工作区 · 底层 / 组合', exact=True).click()
        assert page.locator('#workspace-market .workspace-pane-body').is_visible()
        page.get_by_role('button', name='放大入场监控与订单', exact=True).click()
        assert page.locator('#workspace-entry').evaluate('el=>getComputedStyle(el).position') == 'fixed'
        page.keyboard.press('Escape')
        assert page.locator('.pane-expanded').count() == 0
        # Original prototype layout interactions must preserve the trading flow and inputs.
        posts_before_layout = len([call for call in calls if call[0] == 'POST'])
        page.get_by_role('button', name='调整布局', exact=True).click()
        page.get_by_label('入场监控与订单宽度', exact=True).select_option('6')
        page.get_by_label('已确认计划 · 只读宽度', exact=True).select_option('6')
        assert abs(page.locator('.plan-entry-panel').bounding_box()['width'] - page.locator('.plan-summary').bounding_box()['width']) < 2
        page.get_by_role('button', name='已确认计划 · 只读上移', exact=True).click()
        assert page.locator('.confirmed-workspace > .workspace-grid > .workspace-pane').first.get_attribute('id') == 'workspace-plan'
        page.get_by_role('button', name='拖动已确认计划 · 只读', exact=True).drag_to(page.get_by_role('button', name='拖动入场监控与订单', exact=True))
        assert page.locator('.confirmed-workspace > .workspace-grid > .workspace-pane').first.get_attribute('id') == 'workspace-entry'
        page.get_by_role('button', name='行情工作区 · 底层 / 组合上移', exact=True).click()
        assert page.locator('.confirmed-workspace > .workspace-grid > .workspace-pane').nth(1).get_attribute('id') == 'workspace-market'
        resize = page.get_by_role('button', name='调整入场监控与订单宽高', exact=True)
        resize.scroll_into_view_if_needed()
        handle = resize.bounding_box()
        height_before = page.locator('#workspace-entry .workspace-pane-body').bounding_box()['height']
        page.mouse.move(handle['x'] + handle['width']/2, handle['y'] + handle['height']/2)
        page.mouse.down()
        page.mouse.move(handle['x'] + handle['width']/2, handle['y'] + handle['height']/2 - 60, steps=5)
        page.mouse.up()
        assert abs(page.locator('#workspace-entry .workspace-pane-body').bounding_box()['height'] - (height_before - 60)) < 3
        page.reload()
        page.get_by_role('button', name='查看', exact=True).click()
        page.get_by_role('button', name='开始本次交易', exact=True).wait_for()
        assert page.locator('.confirmed-workspace > .workspace-grid > .workspace-pane').nth(1).get_attribute('id') == 'workspace-market'
        assert abs(page.locator('#workspace-entry .workspace-pane-body').bounding_box()['height'] - (height_before - 60)) < 3
        page.get_by_role('button', name='恢复布局', exact=True).click()
        assert page.locator('.confirmed-workspace > .workspace-grid > .workspace-pane').first.get_attribute('id') == 'workspace-entry'
        assert page.locator('#workspace-entry .workspace-pane-body').evaluate('el=>el.style.height') == ''
        page.get_by_role('button', name='工作区全屏 ⛶', exact=True).click()
        assert page.locator('.sidebar').is_hidden() and page.locator('.topbar').is_hidden()
        page.keyboard.press('Escape')
        assert page.locator('.sidebar').is_visible()
        page.get_by_role('button', name='放大底层走势图', exact=True).click()
        assert page.locator('#workspace-market').evaluate('el=>getComputedStyle(el).position') == 'fixed'
        assert page.locator('#market-underlying').is_visible() and page.locator('#market-net').is_hidden()
        overview = page.locator('.workspace-overview').bounding_box()
        chart_panel = page.locator('#workspace-market').bounding_box()
        assert overview['y'] >= 0 and overview['y'] + overview['height'] < chart_panel['y']
        page.locator('#market-underlying svg .native-candle').first.wait_for()
        assert page.locator('#market-underlying svg').evaluate('el=>Math.abs(el.viewBox.baseVal.width-el.getBoundingClientRect().width)<2')
        page.screenshot(path=str(output / 'workbench-chart-expanded.png'), full_page=False, animations='disabled')
        page.keyboard.press('Escape')
        assert page.locator('.pane-expanded').count() == 0 and page.locator('#market-net').is_visible()
        assert len([call for call in calls if call[0] == 'POST']) == posts_before_layout
        posts_before_settings = len([call for call in calls if call[0] == 'POST'])
        page.get_by_role('button', name='交易设置 ⚙', exact=True).click()
        assert page.locator('#preferences').is_visible()
        assert page.locator('.plan-editor').get_attribute('open') is not None
        assert len([call for call in calls if call[0] == 'POST']) == posts_before_settings
        page.locator('.plan-editor > summary').click()
        page.locator(".plan-editor > summary").click()
        assert page.locator(".plan-legs").get_by_role("columnheader", name="A 报价参考").count() == 1
        assert "4.23" in page.locator(".plan-legs").inner_text()
        assert "模型尚未认证" in page.locator(".plan-legs").inner_text()
        page.locator(".plan-editor > summary").click()
        assert page.locator("body").evaluate("element => getComputedStyle(element).color") == "rgb(33, 50, 70)"
        page.evaluate("window.scrollTo(0,0)")
        page.evaluate("() => new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))")
        page.wait_for_function('window.scrollY === 0 && document.querySelector(".topbar").getBoundingClientRect().top === 0')
        assert abs(page.locator('#workspace-entry').bounding_box()['y'] - page.locator('#workspace-plan').bounding_box()['y']) < 2
        assert 1.95 < page.locator('#workspace-entry').bounding_box()['width'] / page.locator('#workspace-plan').bounding_box()['width'] < 2.1
        page.wait_for_function('''() => [...document.querySelectorAll('.workspace-charts svg')].every(el=>
            Math.abs(el.viewBox.baseVal.width-el.getBoundingClientRect().width)<2)''')
        page.screenshot(path=str(output / "workbench-plan-confirmed-top.png"), full_page=False, animations="disabled")
        page.screenshot(path=str(output / "workbench-plan-confirmed.png"), full_page=True, animations="disabled")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.locator(".plan-entry-panel").bounding_box()["y"] < page.locator(".plan-summary").bounding_box()["y"]
        assert page.locator('.sidebar').bounding_box()['width'] == 48
        assert page.get_by_role('link',name='交易组合',exact=True).is_visible()
        page.wait_for_function("""() => {
            const fields=document.querySelectorAll('.plan-schedule>div');
            return fields.length>1 && Math.abs(fields[0].getBoundingClientRect().top-fields[1].getBoundingClientRect().top)<2;
        }""")
        page.evaluate("window.scrollTo(0,0)")
        page.evaluate("() => new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))")
        page.wait_for_function('window.scrollY === 0')
        page.wait_for_function('''() => [...document.querySelectorAll('.workspace-charts svg')].every(el=>
            Math.abs(el.viewBox.baseVal.width-el.getBoundingClientRect().width)<2)''')
        page.screenshot(path=str(output / "workbench-plan-confirmed-mobile.png"), full_page=True, animations="disabled")
        page.set_viewport_size({"width": 1440, "height": 950})
        page.get_by_role("button", name="开始本次交易").click()
        page.get_by_role("heading", name="交易轮次", exact=True, level=1).wait_for()
        page.get_by_role("heading", name="本轮冻结计划").wait_for()
        assert urlparse(page.url).path == '/options/rounds/round-fixture'
        assert not any("/control-context" in call[1] or "/writer" in call[1] for call in calls)
        # Inspect the same started round in the prototype's holding workspace.
        page.get_by_role('link', name='交易组合', exact=True).click()
        page.get_by_role('button', name='查看', exact=True).click()
        page.locator('#workspace-position:not([hidden])').wait_for()
        assert page.locator('[data-workspace-quantity]').inner_text() == '+2 / -2'
        assert page.locator('#workspace-entry').is_hidden() and page.locator('#workspace-protection').is_visible()
        assert page.locator('[data-workspace-net]').inner_text() == '—'
        assert '费用未齐' in page.locator('[data-workspace-net-note]').inner_text() or '未实时观察' in page.locator('[data-workspace-net-note]').inner_text()
        page.locator('.workspace-owned-legs > summary').click()
        assert page.locator('.workspace-owned-legs tbody tr').count() == 2
        assert page.locator('.workspace-owned-legs tbody tr').first.locator('td').nth(1).inner_text() == '+2'
        assert page.locator('.workspace-owned-legs tbody tr').nth(1).locator('td').nth(1).inner_text() == '-2'
        page.evaluate('window.scrollTo(0,0)')
        page.screenshot(path=str(output/'workbench-position.png'),full_page=True,animations='disabled')
        page.set_viewport_size({'width':390,'height':844})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.evaluate('window.scrollTo(0,0)')
        page.screenshot(path=str(output/'workbench-position-mobile.png'),full_page=True,animations='disabled')
        page.set_viewport_size({'width':1440,'height':950})
        page.get_by_role('link', name='查看本轮成交与操作 →',exact=True).click()
        page.get_by_role('heading',name='本轮冻结计划').wait_for()
        for action, field, value in [("tighten", "new_stop_value", "0.9"), ("reprice", "new_signed_limit", "1.4"), ("close", "requested_groups", "1")]:
            page.get_by_role("button", name="读取最新保护和委托").click()
            page.locator('#round-action-form [name="action"]').select_option(action)
            page.locator('#round-action-form [name="reason"]').fill("原设计主流程调试")
            page.locator(f'#round-action-form [name="{field}"]').fill(value)
            page.get_by_role("button", name="提交此操作", exact=True).click()
            page.get_by_role("button", name="读取操作结果").click()
            page.locator("#control-receipt-result").get_by_text("指令已处理", exact=False).wait_for()
            assert page.get_by_role("button", name="提交此操作", exact=True).is_disabled()
        assert not any("/writer" in call[1] for call in calls)
        page.screenshot(path=str(output / "workbench-round-controls.png"), full_page=True)
        page.get_by_role("button", name="查看紧急接管").click()
        emergency = page.get_by_role("button", name="提交紧急接管", exact=True)
        assert emergency.is_disabled()
        page.locator('[name="emergency_reason"]').fill("原设计紧急接管调试")
        page.locator('[name="confirmed"]').check()
        emergency.click()
        page.get_by_role("button", name="读取操作结果").click()
        page.locator("#control-receipt-result").get_by_text("指令已处理", exact=False).wait_for()
        before_audit=len(calls)
        page.locator('.sidebar nav > a[href="/options/audit"]').click()
        page.locator('.audit-table').wait_for()
        assert page.locator('.sidebar nav > a[href="/options/rounds"],.sidebar nav > a[href="/options/orders"],.sidebar nav > a[href="/options/calendar"],.sidebar nav > a[href="/options/health"]').count() == 0
        assert page.locator('.audit-page-size').inner_text() == '每页 10 条'
        assert not any('/audit/21' in call[1] or '/operations/health' in call[1] for call in calls[before_audit:])
        assert not any(value in page.locator('.audit-table').inner_text() for value in ('round-fixture','basket-fixture','DU-FIXTURE','round.state','OPEN_ACCEPTED'))
        assert not any("/execution?" in call[1] for call in calls)
        applied = dict(category='trading',severity='ERROR',basket_id='basket-fixture',strategy_template_id=selection['structure'])
        for name,value in applied.items():
            page.locator('#audit-filters [name="'+name+'"]').select_option(value)
            page.locator('.audit-table').wait_for()
        download_list('audit',applied)
        page.screenshot(path=str(output/'workbench-list-filters.png'),full_page=True)
        page.set_viewport_size({'width':390,'height':844})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path=str(output/'workbench-list-filters-mobile.png'),full_page=True)
        page.set_viewport_size({'width':1440,'height':950})
        page.locator('[data-detail="21"][data-path="audit"]').click()
        page.get_by_role('heading',name='交易轮次状态更新',exact=True).wait_for()
        assert not any('/execution?' in call[1] for call in calls)
        page.get_by_role('link',name='查看订单与对账 →',exact=True).click()
        page.get_by_text("提交未知，待对账", exact=True).wait_for()
        assert not any("kind=fills" in call[1] or "kind=lots" in call[1] for call in calls)
        assert not page.get_by_role("button", name="重发", exact=True).count()
        page.get_by_text('委托身份与逐腿进度',exact=True).click()
        page.get_by_text('计划 2 · 已成交 1 · 未成交 1 张',exact=True).wait_for()
        assert not any('/identity' in call[1] for call in calls)
        page.get_by_role('button',name='查看券商订单标识',exact=True).click()
        page.get_by_text('native-parent-17',exact=True).wait_for()
        page.get_by_text('native-leg-18',exact=True).wait_for()
        assert len([call for call in calls if '/identity' in call[1]]) == 1
        page.get_by_text('委托身份与逐腿进度',exact=True).click()
        assert len([call for call in calls if '/identity' in call[1]]) == 1
        def download_execution(kind,expected=None):
            with page.expect_download() as pending:
                page.locator('#execution-filters [data-list-export]').click()
            result=pending.value
            scoped=kind in ('reconciliation','lifecycle','deliveries')
            assert result.suggested_filename=='options-'+('' if scoped else 'execution-')+kind+'.csv'
            records=list(csv.DictReader(io.StringIO(Path(result.path()).read_text())))
            assert records[0]['basket_id']=='basket-fixture'
            path='delivery-lots' if kind=='deliveries' else kind if scoped else 'execution'
            call=next(call for call in reversed(calls) if urlparse(call[1]).path.endswith('/'+path+'/export'))
            search=parse_qs(urlparse(call[1]).query)
            assert search=={**({} if scoped else dict(kind=[kind])),**{key:[value] for key,value in (expected or {}).items()}}
            return records
        assert json.loads(download_execution('groups')[0]['legs'])[0]['remaining_contracts']==1
        page.screenshot(path=str(output / "workbench-orders.png"), full_page=True)
        page.get_by_role("tab", name="成交与费用", exact=True).click()
        page.get_by_text("4.123456789012 / 100", exact=True).wait_for()
        page.get_by_text("尚无费用证据", exact=True).wait_for()
        assert not any("kind=lots" in call[1] for call in calls)
        before_execution_query=len(calls)
        execution_form=page.locator('#execution-filters')
        execution_form.locator('[name="status"]').select_option('FILLED')
        execution_form.locator('summary').click()
        execution_form.locator('[name="from_date"]').fill('2026-10-08')
        execution_form.locator('[name="plan_version"]').fill('1')
        assert len(calls)==before_execution_query
        execution_form.get_by_role('button',name='查询',exact=True).click()
        page.get_by_text('4.123456789012 / 100',exact=True).wait_for()
        assert download_execution('fills',dict(status='FILLED',from_date='2026-10-08',plan_version='1'))[0]['price']=='4.123456789012'
        assert not any('kind=lots' in call[1] for call in calls)
        page.screenshot(path=str(output / "workbench-executions.png"), full_page=True)
        assert not any("/fees/pending" in call[1] for call in calls)
        page.get_by_role("button", name="归属账户费用", exact=True).click()
        page.get_by_role("radio", name="选择费用 1", exact=True).wait_for()
        page.get_by_role("radio", name="选择费用 1", exact=True).check()
        page.locator('[name="fee-reason"]').fill("核对原生账单与本笔成交")
        page.screenshot(path=str(output / "workbench-fee-review.png"), full_page=True)
        page.get_by_role("button", name="确认归属此费用", exact=True).click()
        page.get_by_text("费用归属已保存", exact=False).wait_for()
        assert page.get_by_role("button", name="确认归属此费用", exact=True).is_disabled()
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=str(output / "workbench-executions-mobile.png"), full_page=True)
        page.screenshot(path=str(output / "workbench-fee-review-mobile.png"), full_page=True)
        page.get_by_role("button", name="关闭费用归属", exact=True).click()
        page.set_viewport_size({"width": 1440, "height": 950})
        page.get_by_role("tab", name="实际归属持仓", exact=True).click()
        page.get_by_text("lot-fixture", exact=True).wait_for()
        assert download_execution('lots')[0]['signed_remaining_contracts']=='1'
        assert not any('/reconciliation?' in call[1] or '/lifecycle?' in call[1] for call in calls)
        page.get_by_role('tab',name='对账缺口',exact=True).click()
        page.get_by_text('持仓差异',exact=True).wait_for()
        page.get_by_text('账户 broker 张数：2',exact=True).wait_for()
        assert json.loads(download_execution('reconciliation')[0]['facts'])['broker_signed_contracts']==2
        page.screenshot(path=str(output / 'workbench-reconciliation.png'),full_page=True)
        assert not any('/lifecycle-review?' in call[1] for call in calls)
        page.get_by_role('button',name='复核归属',exact=True).click()
        page.get_by_role('heading',name='复核生命周期归属',exact=True).wait_for()
        submit_lifecycle=page.get_by_role('button',name='确认归属本版事件',exact=True)
        assert submit_lifecycle.is_disabled()
        page.get_by_role('spinbutton',name='归属 lot-fixture 张数',exact=True).fill('1')
        assert submit_lifecycle.is_disabled()
        page.locator('[name="lifecycle-reason"]').fill('核对指派活动与原成交归属')
        page.evaluate('() => {window.scrollTo(0,0);return new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));}')
        assert not submit_lifecycle.is_disabled()
        page.screenshot(path=str(output/'workbench-lifecycle-review.png'),full_page=True,animations="disabled")
        page.set_viewport_size({'width':390,'height':844})
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.evaluate('() => {window.scrollTo(0,0);return new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));}')
        page.screenshot(path=str(output/'workbench-lifecycle-review-mobile.png'),full_page=True,animations="disabled")
        page.set_viewport_size({'width':1440,'height':950})
        submit_lifecycle.click()
        page.get_by_text('生命周期归属已保存 · 修订 1 · 交割需复核',exact=True).wait_for()
        assert submit_lifecycle.is_disabled()
        assert not page.locator('#lifecycle-review-result pre').is_visible()
        page.evaluate('() => {window.scrollTo(0,0);return new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));}')
        page.screenshot(path=str(output/'workbench-lifecycle-review-saved.png'),full_page=True,animations="disabled")
        page.get_by_role('button',name='关闭归属复核',exact=True).click()
        assert not any('/lifecycle?' in call[1] for call in calls)
        page.get_by_role('tab',name='生命周期与交割',exact=True).click()
        page.get_by_text('交割需复核',exact=True).wait_for()
        page.get_by_text('2026-10-08 · 仅日期',exact=True).first.wait_for()
        page.get_by_text('归属已撤销',exact=True).wait_for()
        before_lifecycle_query=len(calls)
        form=page.locator('#execution-filters')
        form.locator('summary').click()
        form.locator('[name="from_date"]').fill('2026-10-08')
        form.locator('[name="plan_version"]').fill('1')
        assert len(calls)==before_lifecycle_query
        form.get_by_role('button',name='查询',exact=True).click()
        page.locator('[data-lifecycle-sequence="9"]').wait_for()
        lifecycle_export=download_execution('lifecycle',dict(from_date='2026-10-08',plan_version='1'))
        assert lifecycle_export[0]['cash_delta']=='60000.123456789012'
        assert not any('/lifecycle/9' in call[1] for call in calls)
        page.screenshot(path=str(output / 'workbench-lifecycle.png'),full_page=True)
        page.locator('[data-lifecycle-sequence="9"]').click()
        page.get_by_role('heading',name='生命周期归属回执',exact=True).wait_for()
        page.get_by_text('60000.123456789012',exact=True).wait_for()
        assert not page.locator('#lifecycle-receipt pre').is_visible()
        page.screenshot(path=str(output / 'workbench-lifecycle-detail.png'),full_page=True)
        page.set_viewport_size({'width':390,'height':844})
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path=str(output / 'workbench-lifecycle-mobile.png'),full_page=True)
        page.get_by_role('button',name='关闭归属回执',exact=True).click()
        page.set_viewport_size({'width':1440,'height':950})
        assert not any('/lifecycle/10' in call[1] for call in calls)
        page.locator('[data-lifecycle-sequence="10"]').click()
        page.get_by_text('本版已撤销前版归属；本版期权、股票和现金效果均为零。',exact=True).wait_for()
        assert 'lot-fixture' in page.locator('#lifecycle-receipt').inner_text()
        assert '60000.123456789012' not in page.locator('#lifecycle-receipt').inner_text()
        page.evaluate('() => {window.scrollTo(0,0);return new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));}')
        page.screenshot(path=str(output/'workbench-lifecycle-reversed.png'),full_page=True,animations='disabled')
        page.get_by_role('button',name='关闭归属回执',exact=True).click()
        assert not any('/delivery-lots' in call[1] for call in calls)
        page.get_by_role('tab',name='交割 Lot',exact=True).click()
        page.get_by_text('120000.246913578024',exact=True).wait_for()
        delivery_export=download_execution('deliveries')
        assert delivery_export[0]['signed_remaining_shares']=='-200'
        assert delivery_export[0]['cash_delta']=='120000.246913578024' and delivery_export[0]['effective_at']==''
        assert page.get_by_text('-200',exact=True).is_visible()
        assert '剩余 -200 · 已退出 0 · 预留 0' in page.locator('#execution-content').inner_text()
        assert not page.locator('#execution-content .order-identity').get_attribute('open')
        page.evaluate('() => {window.scrollTo(0,0);return new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));}')
        page.screenshot(path=str(output/'workbench-delivery-lots.png'),full_page=True,animations='disabled')
        page.set_viewport_size({'width':390,'height':844})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.evaluate('() => {window.scrollTo(0,0);return new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));}')
        page.screenshot(path=str(output/'workbench-delivery-lots-mobile.png'),full_page=True,animations='disabled')
        page.set_viewport_size({'width':1440,'height':950})
        before_open=len(calls)
        page.get_by_role('button',name='买回指定 Lot',exact=True).click()
        assert len(calls)==before_open
        form=page.locator('#delivery-close-form')
        form.locator('[name="quantity"]').fill('100')
        form.locator('[name="limit"]').fill('20')
        form.locator('[name="reason"]').fill('核对原交割 Lot 后买回股票')
        page.get_by_role('button',name='确认买回平仓指定股数',exact=True).click()
        page.get_by_text('已核对成交 0 股 · 仍预留 100 股',exact=True).wait_for()
        page.get_by_role('button',name='读取退出结果',exact=True).click()
        page.get_by_text('已核对成交 100 股 · 仍预留 0 股',exact=True).wait_for()
        page.screenshot(path=str(output/'workbench-delivery-close.png'),full_page=True,animations='disabled')
        page.set_viewport_size({'width':390,'height':844})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path=str(output/'workbench-delivery-close-mobile.png'),full_page=True,animations='disabled')
        page.set_viewport_size({'width':1440,'height':950})
        page.get_by_role("button", name="收起委托与成交").click()
        assert page.locator("#execution-content").is_hidden()
        page.locator('.sidebar nav > a[href="/options/audit"]').click()
        page.locator('.audit-table').wait_for()
        assert not any("/basket-fixture/calendar" in call[1] for call in calls)
        page.locator('[data-detail="21"][data-path="audit"]').click()
        page.get_by_role('heading',name='计划动作与到期时间',exact=True).wait_for()
        assert not any("/basket-fixture/calendar" in call[1] for call in calls)
        page.screenshot(path=str(output / "workbench-calendar.png"), full_page=True)
        page.get_by_role('link',name='查看计划动作与到期边界 →',exact=True).click()
        page.get_by_role("heading", name="动作时钟与券商边界", exact=True).wait_for()
        assert "UNKNOWN" in page.locator("#detail").inner_text()
        assert page.locator(".calendar-session").first.get_by_text("未知", exact=True).count() == 3
        assert not page.locator(".technical-details").get_attribute("open")
        page.screenshot(path=str(output / "workbench-calendar-detail.png"), full_page=True)
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=str(output / "workbench-calendar-mobile.png"), full_page=True)
        page.set_viewport_size({"width": 1440, "height": 950})
        page.get_by_role("button", name="返回列表", exact=True).click()
        page.locator('.audit-table').wait_for()
        before_health=len(calls)
        page.get_by_role('link',name='运行健康与自检',exact=False).click()
        page.get_by_role("heading", name="进程与依赖监控", exact=True).wait_for()
        assert "连接可用性尚未探测" in page.locator("#content").inner_text()
        assert page.get_by_role('button',name='检查全部组合',exact=True).is_visible()
        assert not any('/rounds?' in call[1] or '/preflight' in call[1] or '/audit?' in call[1] for call in calls[before_health:])
        assert not any('/operations/diagnostics' in call[1] for call in calls)
        with page.expect_download() as pending_download:
            page.get_by_role('button',name='下载脱敏诊断包',exact=True).click()
        download=pending_download.value
        assert download.suggested_filename == 'options-diagnostics.json'
        report=json.loads(Path(download.path()).read_text())
        assert report['scope'] == 'USER' and 'DU-FIXTURE' not in json.dumps(report)
        page.screenshot(path=str(output / "workbench-health.png"), full_page=True)
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        page.screenshot(path=str(output / "workbench-health-mobile.png"), full_page=True)
        page.set_viewport_size({"width": 1440, "height": 950})
        before_logs=len(calls)
        page.locator('.audit-tabs a[href="/options/audit"]').click()
        page.locator('.audit-table').wait_for()
        download_list('audit')
        assert not any('/audit/21' in call[1] for call in calls[before_logs:])
        page.screenshot(path=str(output / "workbench-audit.png"), full_page=True)
        page.locator('[data-detail="21"][data-path="audit"]').click()
        page.get_by_role("heading", name="交易轮次状态更新", exact=True).wait_for()
        assert page.get_by_role("link", name="核对轮次与交易控制 →", exact=True).get_attribute("href") == "/options/rounds/round-fixture"
        assert not page.get_by_text("start-fixture", exact=True).is_visible()
        page.get_by_role('heading',name='异常堆栈',exact=True).wait_for()
        assert 'fixture.runtime' in page.get_by_label('异常调用堆栈',exact=True).inner_text()
        with page.expect_download() as pending_download:
            page.get_by_role('button',name='下载本轮诊断',exact=True).click()
        report=json.loads(Path(pending_download.value.path()).read_text())
        assert report['scope'] == 'ROUND' and 'DU-FIXTURE' not in json.dumps(report)
        page.screenshot(path=str(output / "workbench-audit-detail.png"), full_page=True)
        assert not any('/performance' in call[1] for call in calls)
        page.get_by_role('link',name='方案绩效',exact=True).click()
        page.get_by_role('link',name='T01 · v1',exact=True).wait_for()
        assert '74.8 USD' in page.locator('#content').inner_text()
        assert not any('/performance/export' in call[1] for call in calls)
        page.screenshot(path=str(output / 'workbench-performance.png'),full_page=True)
        page.set_viewport_size({'width':390,'height':844})
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path=str(output / 'workbench-performance-mobile.png'),full_page=True)
        page.set_viewport_size({'width':1440,'height':950})
        with page.expect_download() as download:
            page.get_by_role('button',name='导出当前明细 CSV',exact=True).click()
        assert download.value.suggested_filename == 'options-performance.csv'
        page.get_by_role('link',name='T01 · v1',exact=True).click()
        page.get_by_role('link',name='核对成交与费用 →',exact=True).wait_for()
        assert page.get_by_role('link',name='核对成交与费用 →',exact=True).get_attribute('href') == '/options/rounds/round-fixture'
        page.screenshot(path=str(output / 'workbench-performance-rounds.png'),full_page=True)
        page.get_by_text('退出现金构成',exact=True).click()
        assert page.get_by_text('期权平仓 340 USD',exact=True).is_visible()
        before_view=len(calls)
        page.locator('#filters [name="view"]').select_option('days')
        assert len(calls)==before_view
        page.get_by_role('button',name='查询',exact=True).click()
        page.get_by_role('columnheader',name='纽约平仓日',exact=True).wait_for()
        page.screenshot(path=str(output/'workbench-performance-days.png'),full_page=True)
        page.set_viewport_size({'width':390,'height':844})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path=str(output/'workbench-performance-days-mobile.png'),full_page=True)
        page.set_viewport_size({'width':1440,'height':950})
        page.get_by_role('link',name='2026-10-08',exact=True).click()
        page.get_by_role('link',name='核对成交与费用 →',exact=True).wait_for()
        assert page.locator('#filters [name="from_date"]').input_value()=='2026-10-08'
        assert page.locator('#filters [name="to_date"]').input_value()=='2026-10-08'
        assert not any('/consent' in call[1] or '/research/batches' in call[1] for call in calls)
        page.get_by_role('link',name='研究同步与设置',exact=True).click()
        page.get_by_role('heading',name='最小化数据同意',exact=True).wait_for()
        assert not page.locator('#research-enabled').is_checked()
        assert page.locator('[name="research_scope"][value="FEES"]').is_disabled()
        assert not any('/research/batches' in call[1] for call in calls)
        page.screenshot(path=str(output / 'workbench-research-settings.png'),full_page=True)
        page.locator('#research-enabled').check()
        assert page.locator('[name="research_scope"][value="ROUND_FACTS"]').is_checked()
        page.locator('[name="research_scope"][value="FEES"]').check()
        page.get_by_role('button',name='保存同意设置',exact=True).click()
        page.get_by_text('已同意上传',exact=True).wait_for()
        assert page.get_by_text('等待确认',exact=True).is_visible()
        assert not any('/research/batches' in call[1] for call in calls)
        page.screenshot(path=str(output / 'workbench-research-enabled.png'),full_page=True)
        page.set_viewport_size({'width':390,'height':844})
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path=str(output / 'workbench-research-mobile.png'),full_page=True)
        page.set_viewport_size({'width':1440,'height':950})
        page.get_by_role('button',name='查看研究批次',exact=True).click()
        page.get_by_role('button',name='查看批次',exact=True).wait_for()
        assert not any('/research/batches/research-fixture' in call[1] for call in calls)
        before_batch_query=len(calls)
        batch_form=page.locator('#research-batch-filters')
        batch_form.locator('[name="state"]').select_option('ACKED')
        batch_form.locator('summary').click()
        batch_form.locator('[name="from_date"]').fill('2026-10-08')
        batch_form.locator('[name="plan_version"]').fill('1')
        assert len(calls)==before_batch_query
        batch_form.get_by_role('button',name='查询',exact=True).click()
        page.get_by_role('button',name='查看批次',exact=True).wait_for()
        batch_request=next(call for call in reversed(calls) if urlparse(call[1]).path.endswith('/research/batches'))
        assert parse_qs(urlparse(batch_request[1]).query)==dict(limit=['50'],state=['ACKED'],from_date=['2026-10-08'],plan_version=['1'])
        download_list('research-batches',dict(state='ACKED',from_date='2026-10-08',plan_version='1'),'/research/batches')
        assert not any('/research/batches/research-fixture' in call[1] for call in calls)
        page.screenshot(path=str(output / 'workbench-research-batches.png'),full_page=True)
        page.get_by_role('button',name='查看批次',exact=True).click()
        page.get_by_role('heading',name='研究批次详情',exact=True).wait_for()
        assert page.get_by_role('link',name='核对对应交易轮次 →',exact=True).get_attribute('href') == '/options/rounds/round-fixture'
        assert not page.locator('.audit-json').is_visible()
        page.screenshot(path=str(output / 'workbench-research-batch-detail.png'),full_page=True)
        page.get_by_role('button',name='← 返回列表',exact=True).click()
        page.get_by_role('button',name='停止研究上传',exact=True).click()
        page.get_by_text('已停止',exact=True).wait_for()
        assert not page.locator('#research-enabled').is_checked()
        # The same original round's completed phase is read-only until an
        # explicit next start; no additional trading scenario or POST.
        closed = True
        archive_posts=len([call for call in calls if call[0]=='POST'])
        archive_exports=len([call for call in calls if urlparse(call[1]).path.endswith('/performance/export')])
        page.get_by_role('link',name='交易组合',exact=True).click()
        page.get_by_role('button',name='查看',exact=True).click()
        page.locator('.archive-workspace #workspace-results:not([hidden])').wait_for()
        page.locator('#workspace-results .archive-rounds').wait_for()
        assert page.locator('#workspace-entry').is_hidden() and page.locator('#workspace-position').is_hidden()
        assert page.locator('#workspace-protection').is_hidden() and page.locator('#workspace-archive').is_visible()
        assert page.locator('[data-workspace-quantity]').inner_text()=='0 / 0'
        assert page.locator('[data-workspace-net]').inner_text()=='74.8'
        assert '已完成轮次' in page.locator('#workspace-results').inner_text()
        assert '74.8' in page.locator('#workspace-results').inner_text()
        assert len([call for call in calls if urlparse(call[1]).path.endswith('/performance/export')])==archive_exports
        with page.expect_download() as archive_download:
            page.get_by_role('button',name='导出本组合轮次报告 CSV',exact=True).click()
        assert archive_download.value.suggested_filename=='options-basket-rounds.csv'
        exported=list(csv.DictReader(io.StringIO(Path(archive_download.value.path()).read_text())))
        assert exported[0]['round_id']=='round-fixture' and exported[0]['environment']=='PAPER'
        export_request=next(call for call in reversed(calls) if urlparse(call[1]).path.endswith('/performance/export'))
        assert export_request[0]=='GET'
        assert parse_qs(urlparse(export_request[1]).query)==dict(basket_id=['basket-fixture'],environment=['PAPER'],view=['rounds'])
        assert page.get_by_role('button',name='手动开始下一轮',exact=True).is_visible()
        assert 'basket_id=basket-fixture' in page.get_by_role('link',name='查看本组合绩效报表 →',exact=True).get_attribute('href')
        page.evaluate('window.scrollTo(0,0)')
        page.screenshot(path=str(output/'workbench-archive.png'),full_page=True,animations='disabled')
        page.set_viewport_size({'width':390,'height':844})
        page.evaluate('() => new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path=str(output/'workbench-archive-mobile.png'),full_page=True,animations='disabled')
        page.set_viewport_size({'width':1440,'height':950})
        page.get_by_role('button',name='查看原分析与确认快照',exact=True).click()
        assert page.locator('.plan-editor').get_attribute('open') is not None
        assert page.locator('#preferences').is_hidden()
        page.get_by_role('button',name='原合约重新评估',exact=True).click()
        assert page.locator('#preferences').is_visible()
        assert len([call for call in calls if call[0]=='POST'])==archive_posts
        assert not any('/accounts/current' in call[1] or '/templates/install' == urlparse(call[1]).path.removeprefix('/options-api/v1') for call in calls)
        page.get_by_role('link',name='账户与 Adapter 能力',exact=True).click()
        page.get_by_role('heading',name='当前执行账户',exact=True).wait_for()
        assert page.get_by_role('cell',name='暂不可用于入场',exact=False).is_visible()
        assert page.get_by_role('link',name='管理账户连接 ↗',exact=True).get_attribute('href') == '/settings'
        assert page.get_by_text('已实现，未认证',exact=True).count() == 2
        page.evaluate('window.scrollTo(0,0)')
        page.evaluate('()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
        page.screenshot(path=str(output/'workbench-account-capabilities.png'),full_page=True,animations='disabled')
        page.set_viewport_size({'width':390,'height':844})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.evaluate('window.scrollTo(0,0)')
        page.evaluate('()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
        page.screenshot(path=str(output/'workbench-account-capabilities-mobile.png'),full_page=True,animations='disabled')
        page.set_viewport_size({'width':1440,'height':950})
        page.get_by_role('link',name='本地已安装规则',exact=True).click()
        page.get_by_role('button',name='查看定义',exact=True).first.wait_for()
        assert not any('/templates/installed/T01/1' in call[1] for call in calls)
        page.get_by_role('button',name='查看定义',exact=True).first.click()
        page.get_by_role('heading',name='T01 · v1 定义',exact=True).wait_for()
        assert 'quote-boundary/1' in page.locator('#installed-template-detail .audit-json').inner_text()
        assert page.get_by_role('link',name='1 个当前组合 →',exact=True).get_attribute('href') == '/options/baskets?template_id=T01&template_version=1'
        page.evaluate('window.scrollTo(0,0)')
        page.evaluate('()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
        page.screenshot(path=str(output/'workbench-installed-templates.png'),full_page=True,animations='disabled')
        page.set_viewport_size({'width':390,'height':844})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.evaluate('window.scrollTo(0,0)')
        page.evaluate('()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
        page.screenshot(path=str(output/'workbench-installed-templates-mobile.png'),full_page=True,animations='disabled')
        page.set_viewport_size({'width':1440,'height':950})
        page.get_by_role('button',name='收起',exact=True).click()
        assert page.locator('#installed-template-detail').is_hidden()
        assert len([call for call in calls if call[0]=='POST']) == archive_posts
        assert not any('/accounts/current/limits' in call[1] for call in calls)
        page.get_by_role('link',name='账户与 Adapter 能力',exact=True).click()
        page.get_by_role('button',name='查看账户限额',exact=True).wait_for()
        assert not any('/accounts/current/limits' in call[1] for call in calls)
        page.get_by_role('button',name='查看账户限额',exact=True).click()
        page.locator('#account-limits-form').wait_for()
        page.get_by_label('账户购买力占用上限',exact=False).fill('6000')
        page.get_by_role('button',name='保存账户限额',exact=True).click()
        page.get_by_text('账户限额已保存，后续准入检查立即使用。',exact=True).wait_for()
        assert page.get_by_label('账户购买力占用上限',exact=False).input_value()=='6000'
        page.screenshot(path=str(output/'workbench-account-limits.png'),full_page=True,animations='disabled')
        page.set_viewport_size({'width':390,'height':844})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path=str(output/'workbench-account-limits-mobile.png'),full_page=True,animations='disabled')
        page.set_viewport_size({'width':1440,'height':950})
        page.get_by_role('button',name='收起限额',exact=True).click()
        assert page.locator('#account-limits-panel').is_hidden()
        page.get_by_role('link',name='本地已安装规则',exact=True).click()
        page.locator('#install-template-file').wait_for(state='attached')
        page.locator('#install-template-file').set_input_files(dict(name='template.json',mimeType='application/json',buffer=b'{"jws":"isolated-template-file"}'))
        page.get_by_text('已安装 pricing-fixture v1。已确认计划保留原版本。',exact=True).wait_for()
        page.get_by_role("link", name="接收箱", exact=True).click()
        page.locator("#upload").set_input_files(dict(name="signed-options.json", mimeType="application/json", buffer=b'{"jws":"isolated-fixture"}'))
        page.get_by_role("heading", name="方案来源与复核").wait_for()
        assert len([call for call in calls if call[0] == "POST"]) == 21
        assert not errors, errors
        page.screenshot(path=str(output / "workbench-desktop.png"), full_page=True)
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=str(output / "workbench-mobile.png"), full_page=True)
        browser.close()
