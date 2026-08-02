from ati_shared_sdk.common.schemas import (
    InstrumentRefV1,
    TradeSignal,
    compute_runtime_contract_hash,
    project_legacy_trade_signal_to_strategy_intent_v2,
)
from ati_shared_sdk.common.effective_runtime_plan import (
    EffectiveRuntimePlanCompileRequestV1,
    compile_effective_runtime_plan_shadow,
)
from ati_shared_sdk.common.single_asset_oms import (
    SingleAssetOmsEventV1,
    apply_single_asset_oms_event,
    create_single_asset_portfolio_state,
    register_order_intent_v2,
)
from ati_shared_sdk.common.schemas import OrderIntentV2
from ati_shared_sdk.common.execution_templates import FEE_PROFILE_IBKR_DEFAULT
from ati_shared_sdk.common.runtime_profiles import snapshot_fee_profile

HASH_A = "a" * 64
HASH_B = "b" * 64
HASH_C = "c" * 64
HASH_D = "d" * 64


def _shadow_plan_hash() -> str:
    policy_types = (
        "strategy_risk",
        "account_risk",
        "asset_risk",
        "strategy_exit",
        "asset_exit",
        "account_execution",
        "execution_quality",
        "simulation_environment",
    )
    request = EffectiveRuntimePlanCompileRequestV1.model_validate(
        {
            "schemaVersion": "effective-runtime-plan-compile-request.v1",
            "planId": "runtime-plan:shadow:001",
            "environment": "simulation",
            "workflowId": "workflow:single-asset",
            "workflowVersion": 3,
            "strategySpecHash": HASH_A,
            "deploymentId": "deployment:simulation:001",
            "accountId": "account:simulation:001",
            "deploymentBindingHash": HASH_B,
            "instruments": [
                {
                    "schemaVersion": "instrument.v1",
                    "instrumentId": "future:MNQ:202609:CME",
                    "assetClass": "FUTURE",
                    "displaySymbol": "MNQU6",
                    "rootSymbol": "MNQ",
                    "venue": "CME",
                    "quoteCurrency": "USD",
                    "settlementCurrency": "USD",
                    "expiry": "2026-09-18",
                    "contractMultiplier": "2",
                    "tickSize": "0.25",
                    "quantityStep": "1",
                    "minimumQuantity": "1",
                    "tradingCalendarId": "CME_EQUITY_INDEX",
                    "valuationPolicyId": "future.usd.v1",
                    "metadataVersion": 4,
                }
            ],
            "bindingSnapshots": [
                {
                    "schemaVersion": "instrument-binding-snapshot.v1",
                    "bindingId": "binding:mnq:simulation:v1",
                    "instrumentId": "future:MNQ:202609:CME",
                    "executionTargetId": "execution-target:simulation:001",
                    "marketDataTargetId": "market-data-target:cloud:001",
                    "adapterId": "adapter:simulation:v1",
                    "brokerSymbol": "MNQU6",
                    "metadataVersion": 4,
                    "capabilityHash": HASH_C,
                    "resolvedAt": "2026-08-02T00:00:00Z",
                }
            ],
            "policyRefs": [
                {
                    "policyType": policy_type,
                    "policyId": f"policy:{policy_type}:001",
                    "version": "1",
                    "contentHash": HASH_A,
                }
                for policy_type in policy_types
            ],
            "profileRefs": [
                {"kind": "fee", "profileId": "fee:ibkr:v1", "version": "1", "contentHash": HASH_A},
                {"kind": "cost", "profileId": "cost:default:v1", "version": "1", "contentHash": HASH_B},
                {"kind": "fill", "profileId": "fill:next-bar:v1", "version": "1", "contentHash": HASH_C},
                {"kind": "execution", "profileId": "execution:sim:v1", "version": "1", "contentHash": HASH_D},
            ],
            "compiledAt": "2026-08-02T00:00:00Z",
        }
    )
    return compile_effective_runtime_plan_shadow(request).plan_hash or ""


def _single_asset_replay_hash() -> str:
    state = create_single_asset_portfolio_state(
        state_id="state:single:001",
        run_id="run:001",
        deployment_id="deployment:paper:001",
        position_group_id="position-group:paper:mnq",
        instrument_id="future:MNQ:202609:CME",
        execution_target_id="execution-target:paper:001",
        event_time="2026-08-02T00:00:00Z",
    )
    intent = OrderIntentV2.model_validate(
        {
            "schemaVersion": "order-intent.v2",
            "intentId": "order-intent:entry",
            "commandId": "command:entry",
            "clientOrderId": "client-order:entry",
            "strategyIntentId": "strategy-intent:entry",
            "positionGroupId": "position-group:paper:mnq",
            "instrumentId": "future:MNQ:202609:CME",
            "executionTargetId": "execution-target:paper:001",
            "side": "BUY",
            "quantityDecimal": "1",
            "orderType": "MARKET",
            "timeInForce": "DAY",
            "reduceOnly": False,
            "riskDecisionId": "risk-decision:entry",
            "riskReservationId": "risk-reservation:entry",
            "executionPolicyId": "execution-policy:paper:001",
            "effectiveRuntimePlanHash": HASH_A,
            "eventTime": "2026-08-02T00:00:01Z",
            "availableAt": "2026-08-02T00:00:01Z",
        }
    )
    state = register_order_intent_v2(state, intent)
    for payload in (
        {
            "schemaVersion": "single-asset-oms-event.v1",
            "eventId": "event:accepted",
            "eventType": "ORDER_ACCEPTED",
            "commandId": "command:entry",
            "clientOrderId": "client-order:entry",
            "instrumentId": "future:MNQ:202609:CME",
            "executionTargetId": "execution-target:paper:001",
            "eventTime": "2026-08-02T00:00:02Z",
            "availableAt": "2026-08-02T00:00:02Z",
        },
        {
            "schemaVersion": "single-asset-oms-event.v1",
            "eventId": "event:fill",
            "eventType": "FILL",
            "commandId": "command:entry",
            "clientOrderId": "client-order:entry",
            "instrumentId": "future:MNQ:202609:CME",
            "executionTargetId": "execution-target:paper:001",
            "fillId": "fill:fill",
            "fillQuantityDecimal": "1",
            "fillPriceDecimal": "100",
            "feeDecimal": "0.25",
            "eventTime": "2026-08-02T00:00:03Z",
            "availableAt": "2026-08-02T00:00:03Z",
        },
    ):
        state = apply_single_asset_oms_event(state, SingleAssetOmsEventV1.model_validate(payload))
    return state.compute_state_hash()


def test_local_runtime_consumes_same_canonical_u1_instrument_contract() -> None:
    instrument = InstrumentRefV1.model_validate(
        {
            "schemaVersion": "instrument.v1",
            "instrumentId": "future:ES:202609:CME",
            "assetClass": "FUTURE",
            "displaySymbol": "ESU6",
            "rootSymbol": "ES",
            "venue": "CME",
            "quoteCurrency": "USD",
            "settlementCurrency": "USD",
            "expiry": "2026-09-18",
            "contractMultiplier": "50.000",
            "tickSize": "0.2500",
            "quantityStep": 1,
            "minimumQuantity": "1.0",
            "tradingCalendarId": "CME_EQUITY_INDEX",
            "valuationPolicyId": "future.usd.v1",
            "metadataVersion": 1,
        }
    )

    assert instrument.schema_version == "instrument.v1"
    assert compute_runtime_contract_hash(instrument) == (
        "a93d0e5fff4b5cc44c58c681942d6e79939cb5dbc96eb7aec0455170f19901c8"
    )


def test_local_runtime_projects_same_legacy_signal_to_same_shadow_intent() -> None:
    signal = TradeSignal.model_validate(
        {
            "signalId": "signal:buy:001",
            "symbol": "MNQ",
            "action": "buy",
            "confidence": 0.8,
            "timeframe": "1h",
            "ts": "2026-08-02T00:00:00Z",
            "reason": "context confirmed",
            "trace": {
                "workflowId": "workflow:mtf",
                "runId": "run:001",
                "decisionTraceId": "decision:001",
            },
        }
    )

    shadow = project_legacy_trade_signal_to_strategy_intent_v2(
        signal,
        instrument_id="future:MNQ:202609:CME",
        deployment_id="deployment:shadow:001",
        default_quantity="2",
    )

    assert shadow.source_timeframe == "1h"
    assert compute_runtime_contract_hash(shadow) == (
        "f13385c8cd45b81a5219563dc6a1b78376c63ff296113c13896e5beb05f7c8e1"
    )


def test_local_runtime_consumes_same_effective_runtime_plan_shadow() -> None:
    assert _shadow_plan_hash() == "d9c927992fe065deab0605739a7d0ec079ddf056ac51b562f68cd8cd3de1718f"


def test_local_runtime_replays_same_single_asset_oms_shadow() -> None:
    assert _single_asset_replay_hash() == "90ee038204c3e09114767264d97ac9990ff468a4931367e373efdb2db206bb9e"


def test_local_runtime_materializes_same_versioned_fee_profile_snapshot() -> None:
    assert snapshot_fee_profile(FEE_PROFILE_IBKR_DEFAULT).content_hash == (
        "1196c5ca5befc6545c5a843c14253cd8c1ac459522722739c974506c005f3a8d"
    )
