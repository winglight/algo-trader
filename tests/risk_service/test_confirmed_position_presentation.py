"""Presentation proof only: no broker, account, or order service is contacted."""
import ast
import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.risk_service import strategy_positions as positions


def _isolated_methods(path, names, globals):
    tree = ast.parse(Path(path).read_text())
    retained = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            node.decorator_list = []
            retained.append(node)
        if isinstance(node, ast.ClassDef) and node.name == 'PositionProtection':
            retained.extend(child for child in node.body
                            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name in names)
    tree.body = retained
    exec(compile(tree, path, 'exec'), globals)
    return [globals[name] for name in names]


def _proof(account='A', id='first', profile='paper-profile', env='PAPER'):
    return dict(schemaVersion="strategy-position-presentation-scope.v1",
                brokerAccountId=id, brokerProfileId=profile,
                brokerEnvironment=env, accountFingerprint=sha256(account.encode()).hexdigest())


@dataclass
class Lot:
    symbol: str = "MNQ"
    account: str = "A"
    contract_id: int = 50
    local_symbol: str = "MNQZ6"
    quantity: float = 2.0
    avg_cost: float = 26000.0
    position_owner_id: str = "MANUAL"
    position_owner_name: str | None = None
    position_lifecycle_id: str = "Lot1"
    position_opened_at: datetime = datetime(2026,11,23,14,31,tzinfo=timezone.utc)
    position_workflow_id: str | None = None
    position_spec_hash: str | None = None
    position_entry_links: tuple = ()
    atr_value: float | None = None


def test_two_accounts_and_expiries_never_borrow_projection():
    async def exercise():
        a, b = Lot(), Lot(account="B", position_lifecycle_id="Lot2")
        other = replace(a, contract_id=51, local_symbol="MNQH7", position_lifecycle_id="Lot3")
        def row(lot):
            return dict(account=lot.account, symbol=lot.symbol, contractId=lot.contract_id,
                        localSymbol=lot.local_symbol, side="LONG", quantity=2, avgCost=lot.avg_cost,
                        ownerId="MANUAL", positionId=lot.position_lifecycle_id, strategyName="Manual",
                        openedAt=lot.position_opened_at.isoformat(), entryLinks=[])
        service = SimpleNamespace(
            _orders_client=SimpleNamespace(strategy_positions=AsyncMock(return_value={
                "schemaVersion":"strategy-positions.v1", "presentationScope":_proof(),
                "positions":[row(a), row(b), row(other)],
            })),
            _exit_position_epsilon=1e-9, _spec_runtime_registry=SimpleNamespace(
                resolve_by_strategy_identity=lambda **kwargs:None),
            _parse_datetime_value=datetime.fromisoformat,
        )
        selected = {}
        owned = await positions.contexts(service, a, display_scope=selected)
        assert [candidate.position_lifecycle_id for candidate in owned] == ["Lot1"]
        service._orders_client.strategy_positions.assert_awaited_once()
        # Even when a newer scope would be returned from the source, a
        # quote/summary cache hit must neither probe nor retag the old lot.
        response = service._orders_client.strategy_positions.return_value
        service._orders_client.strategy_positions.return_value = {
            **response, "presentationScope":_proof(id="other", profile="different", env="LIVE"),
        }
        retained = {}
        assert [candidate.position_lifecycle_id for candidate in await positions.contexts(
            service, a, display_scope=retained)] == ["Lot1"]
        assert retained == _proof()
        service._orders_client.strategy_positions.assert_awaited_once()
        service._orders_client.strategy_positions.return_value = response
        assert selected == _proof()
        foreign = {}
        assert await positions.contexts(service, b, display_scope=foreign) == []
        assert foreign == {}
        # Existing execution contexts remain unchanged by the presentation switch.
        assert [candidate.position_lifecycle_id for candidate in await positions.contexts(service, b)] == ["Lot2"]
        scoped_expiry = {}
        owned_other = await positions.contexts(service, other, display_scope=scoped_expiry)
        assert [candidate.position_lifecycle_id for candidate in owned_other] == ["Lot3"]
        for override in ([1], None, {**_proof(), "brokerEnvironment":[]},
                         {**_proof(), "brokerEnvironment":{"value":"PAPER"}},
                         {**_proof(), "brokerProfileId":{"value":"first"}},
                         {**_proof(), "accountFingerprint":[_proof()["accountFingerprint"]]}):
            service._orders_client.strategy_positions.return_value = {**response, "presentationScope":override}
            output = {}
            assert [candidate.position_lifecycle_id for candidate in await positions.contexts(
                service, a, refresh=True, display_scope=output)] == ["Lot1"]
            assert output == {}
            assert [candidate.position_lifecycle_id for candidate in await positions.contexts(service, a)] == ["Lot1"]
        assert positions.confirmed_projection(b, _proof(), mode="risk_market",
                                               risk_stop=26000, risk_target=26100) == {}
        assert positions.confirmed_projection(replace(a, contract_id=None), _proof(),
                                               mode="risk_market", risk_stop=26000, risk_target=26100) == {}
        assert positions.confirmed_projection(replace(a, position_lifecycle_id=""), _proof(),
                                               mode="risk_market", risk_stop=26000, risk_target=26100) == {}
    asyncio.run(exercise())


def test_saved_broker_stop_is_unconfirmed_without_fresh_attested_native_evidence():
    lot = Lot()
    output = positions.confirmed_projection(lot, _proof(), mode="broker_stp",
                                            risk_stop=25950, risk_target=26200, saved_stop=26030)
    assert output["broker_account_id"] == "first" and output["broker_environment"] == "PAPER"
    assert output["broker_profile_id"] == "paper-profile"
    assert output["confirmed_protection"] == {
        "stop_loss_price":None, "take_profit_price":26200,
        "stop_loss_source":None, "take_profit_source":"risk_trigger",
        "saved_unconfirmed_stop_loss_price":26030,
    }
    unknown_routing = positions.confirmed_projection(lot, _proof(), mode=None,
                                                      risk_stop=26030, risk_target=26200, saved_stop=26030)
    assert unknown_routing["confirmed_protection"]["stop_loss_price"] is None
    assert unknown_routing["confirmed_protection"]["saved_unconfirmed_stop_loss_price"] == 26030
    chart_preview_only = positions.confirmed_projection(lot, _proof(), mode="broker_stp",
                                                        risk_stop=25950, risk_target=None)
    assert chart_preview_only["confirmed_protection"]["stop_loss_price"] is None
    assert "saved_unconfirmed_stop_loss_price" not in chart_preview_only["confirmed_protection"]
    assert chart_preview_only["confirmed_protection"]["take_profit_price"] is None


def test_only_current_working_stop_for_same_lot_is_confirmed_during_price_changes():
    lot = Lot()
    proof = {"positionId": "Lot1", "ownerId": "MANUAL", "contractId": 50, "status": "Submitted",
             "side": "SELL", "remainingQuantity": 2, "price": 26030,
             "observedAt": datetime.now(timezone.utc).isoformat()}

    def project(working, saved):
        return positions.confirmed_projection(lot, _proof(), mode="broker_stp", risk_stop=saved,
            risk_target=26200, saved_stop=saved, working_broker_stop=working)["confirmed_protection"]

    assert project(proof, 26030)["stop_loss_source"] == "broker_stp"
    assert "saved_unconfirmed_stop_loss_price" not in project(proof, 26030)
    pending = project(proof, 26040)
    assert pending["stop_loss_price"] == 26030 and pending["saved_unconfirmed_stop_loss_price"] == 26040
    updated = project({**proof, "price": 26040}, 26040)
    assert updated["stop_loss_price"] == 26040 and "saved_unconfirmed_stop_loss_price" not in updated
    for override in ({"positionId": "other"}, {"contractId": 51}, {"ownerId": "unexpected"},
                     {"side": "BUY"}, {"remainingQuantity": 1}, {"status": "Cancelled"},
                     {"observedAt": (datetime.now(timezone.utc) - timedelta(seconds=6)).isoformat()}):
        unconfirmed = project({**proof, **override}, 26030)
        assert unconfirmed["stop_loss_price"] is None and unconfirmed["saved_unconfirmed_stop_loss_price"] == 26030


def test_gateway_default_compact_projection_omits_logs_and_unverified_rows():
    from fastapi.responses import JSONResponse
    import json
    compact = SimpleNamespace(symbol="MNQ", settings={}, runtime={
        "strategy_positions": [{"position_id":"proved", "confirmed_protection":{"stop_loss_price":26000}},
                               {"position_id":"unbound", "stop_loss_price":20000}],
        "ownership_status":"verified", "contract_id":50,
    }, stats={})
    response = SimpleNamespace(items=[compact], timestamp="wall-clock", logs=[{"secret":"not forwarded"}])
    client = SimpleNamespace(exit_summary=AsyncMock(return_value=response))
    get_summary, = _isolated_methods("src/server/routes/risk.py", ["get_exit_summary"], {
        "_get_risk_client":lambda request:client, "Request":object,
        "Query":lambda default,*args,**kwargs:default, "Depends":lambda *_:None,
        "get_current_user":None,"ExitSummaryResponse":object,"JSONResponse":JSONResponse,
        "AuthenticatedUser":object,
    })
    result = asyncio.run(get_summary(object(), include_details=False, user=object()))
    payload = json.loads(result.body)
    assert set(payload) == {"items","timestamp"}
    assert payload["items"][0]["runtime"]["strategy_positions"] == [
        {"position_id":"proved", "confirmed_protection":{"stop_loss_price":26000}}
    ]
    assert asyncio.run(get_summary(object(), include_details=True, user=object())) is response


def test_exact_saved_risk_trigger_not_a_chart_value():
    lot = Lot()
    empty = positions.confirmed_projection(lot, _proof(), mode="risk_market",
                                           risk_stop=None, risk_target=None)
    assert empty["confirmed_protection"] == {
        "stop_loss_price":None, "take_profit_price":None,
        "stop_loss_source":None, "take_profit_source":None,
    }
    eligible = positions.confirmed_projection(lot, _proof(), mode="risk_market",
                                               risk_stop=25950, risk_target=26200)
    assert eligible["confirmed_protection"]["stop_loss_price"] == 25950
    assert eligible["confirmed_protection"]["stop_loss_source"] == "risk_market"
    assert eligible["confirmed_protection"]["take_profit_price"] == 26200


def test_native_scope_exports_environment_only_if_confirmed_on_both_reads():
    class AccountError(Exception):
        pass
    class ScopeError(AccountError):
        pass
    get_scope, = _isolated_methods("src/broker_runner/performance_scope.py", ["persisted_performance_scope"], {
        "Any":object,"PerformanceAccountScopeError":ScopeError,
        "BrokerAccountManagementError":AccountError,
        "log_account_scope_failure":lambda *_a, **_k:None, "LOGGER":None,
    })
    profile = SimpleNamespace(profile_id="demo",id=4,adapter_type="ibkr_paper",current_broker_account_id="logical42",revision=2)
    account = dict(profile_id=4,id="logical42",broker_account_ref="native-fake-ref",performance_ref_unique=1)
    def call(*values):
        repository = SimpleNamespace(get_profile=AsyncMock(return_value=profile), account_view=AsyncMock(side_effect=values))
        return asyncio.run(get_scope(SimpleNamespace(repository=repository), "demo", "ibkr_paper"))
    verified = {**account,"environment":"LIVE","environment_source":"USER_CONFIRMED"}
    assert call(verified, verified)["brokerEnvironment"] == "LIVE"  # Never infer from the adapter name.
    assert "brokerEnvironment" not in call(account, account)
    assert "brokerEnvironment" not in call(verified, {**verified, "environment":"PAPER"})
    assert "brokerEnvironment" not in call({**verified, "environment_source":"DEFAULT"}, verified)
    assert "brokerEnvironment" not in call(verified, {**verified, "performance_ref_unique":0})
    assert "brokerEnvironment" not in call({**verified, "performance_ref_unique":None}, verified)


def test_put_first_sets_each_side_of_manual_and_fixed_copilot_lifecycle(monkeypatch):
    """Run the unchanged production route and actual fixed-Copilot branch."""
    import sys
    from fastapi import HTTPException
    async def exercise():
        for copilot in (False, True):
            saved = {}
            async def save(context, field, price):
                assert context.position_lifecycle_id == "LotNew"
                saved[field] = price
            def restore_state(**_):
                return None
            runtime = SimpleNamespace(_lock=asyncio.Lock(), _restore_spec_ee_state=AsyncMock(side_effect=restore_state),
                                      publish_exit_summary_snapshot=AsyncMock())
            state = SimpleNamespace(risk=SimpleNamespace())
            edit, = _isolated_methods("src/risk_service/position_protection.py", ["edit_trailing_level"], {
                "ee_state":lambda *_:state, "mode_override":lambda *_:None, "trailing_points":lambda *_:{},
            })
            protection = SimpleNamespace(service=runtime, save_level=AsyncMock(side_effect=save),
                edit_manual_level=AsyncMock(side_effect=save),
                routing=AsyncMock(return_value=("ibkr", "broker_stp")), confirmed=lambda _:None, schedule=AsyncMock())
            # Scheduling is a synchronous enqueue; never invoke a native transport.
            from unittest.mock import Mock
            protection.schedule = Mock()
            protection.edit_trailing_level = lambda record, context, field, price: edit(
                protection, record, context, field, price)
            runtime._position_protection = protection
            context = SimpleNamespace(symbol="MNQ",market_price=26000,quantity=2,position_lifecycle_id="LotNew")
            record = object()
            locate = AsyncMock(return_value=(record,context,"FUT"))
            monkeypatch.setitem(sys.modules,"src.risk_service.position_protection",SimpleNamespace(
                editable_position=locate, is_copilot_protection=lambda _:copilot))
            route, = _isolated_methods("src/risk_service/routes/exit_engine.py", ["update_position_exit_level"], {
                "Request":object, "PositionExitLevelUpdate":object, "HTTPException":HTTPException,
                "_get_service":lambda _:runtime, "resolve_min_price_increment":lambda *_:0.25,
            })
            async def put(field, price):
                return await route(None,SimpleNamespace(symbol="MNQ",contract_id=50,position_id="LotNew",
                                                         field=field,price=price),"logical-42")
            assert saved == {}
            result = await put("tp", 26019.99)
            assert result["field"] == "tp" and saved == {"tp":26020.0}
            protection.schedule.assert_not_called()
            result = await put("sl", 25990.01)
            assert result["desired_price"] == 25990.0 and saved == {"sl":25990.0,"tp":26020.0}
            protection.schedule.assert_called_once_with(record, context, 25990.0)
            before = dict(saved)
            try:
                await put("sl",26010.0)
            except HTTPException as exc:
                assert exc.status_code == 409 and exc.detail == "exit_level_on_wrong_side_of_market"
            else:
                raise AssertionError("accepted a same-side stop")
            assert saved == before
            locate.assert_awaited_with(runtime,symbol="MNQ",contract_id=50,
                                      position_id="LotNew",broker_account_id="logical-42")
    asyncio.run(exercise())
