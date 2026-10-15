def performance_client(repository):
    """Exercise the actual Orders API and SDK serialization in SPEC tests."""
    import httpx
    from fastapi import FastAPI
    from ati_shared_sdk.common.orders_api import OrderServiceClient
    from src.orders.routes.orders import router

    app = FastAPI()
    app.state.order_repository = repository
    app.include_router(router)
    return OrderServiceClient("http://orders", transport=httpx.ASGITransport(app=app))


def execution(identifier, order, side, quantity, price, owner, fee, **extra):
    deployment = int(owner.split(":")[-1]) if owner.startswith("spec-deployment:") else None
    return dict(
        id=order,
        adapter_id="ib",
        account="DU1",
        symbol="AAPL",
        instrument_id="stk:AAPL",
        sec_type="STK",
        adapter_execution_id=identifier,
        fill_adapter_id="ib",
        fill_time="2026-10-01T14:00:00Z",
        execution_quantity=quantity,
        execution_price=price,
        execution_commission=fee,
        execution_currency="USD",
        execution_fee_currency="USD",
        execution_pnl_currency="USD",
        execution_multiplier=1,
        fill_metadata={"extensions": {"accounting": {"performanceVersion": "fill-lot-performance.v2"}}},
        metrics_owner_id=owner,
        deployment_id=deployment,
        package_id=deployment,
        package_version_id=deployment,
        strategy_name=owner,
        side=side,
        filled_quantity=quantity,
        **extra,
    )


def shared_close():
    return [
        execution("a", 1, "BUY", 10, 100, "spec-deployment:1", 1),
        execution("b", 2, "BUY", 20, 110, "spec-deployment:2", 2),
        execution(
            "c",
            3,
            "SELL",
            20,
            120,
            "RISK",
            3,
            entry_order_links=[
                {"order_id": 1, "quantity": 10, "strategy_id": "spec-deployment:1"},
                {"order_id": 2, "quantity": 10, "strategy_id": "spec-deployment:2"},
            ],
        ),
    ]


class FactsRepository:
    def __init__(self, rows=None):
        self.rows = shared_close() if rows is None else rows
        self.calls = []

    async def fetch_all(self, sql, params=()):
        self.calls.append((sql, params))
        assert "SUM(" not in sql, "Do not aggregate old order PnL"
        return self.rows

    async def list_packages(self):
        return [{"id": i, "name": f"Strategy {i}", "package_key": str(i)} for i in (1, 2)]

    async def list_deployments(self):
        return [
            {
                "deployment_id": i,
                "package_id": i,
                "version_id": i,
                "package_key": str(i),
                "package_name": f"Strategy {i}",
                "version_label": "v1",
                "status": "stopped",
            }
            for i in (1, 2)
        ]

    async def list_versions_for_package(self, package_id):
        return [{"id": package_id}]

    async def get_package(self, identifier):
        return {"id": identifier, "name": f"Strategy {identifier}", "package_key": str(identifier)}

    async def get_deployment(self, identifier):
        return next(
            (d for d in await self.list_deployments() if d["deployment_id"] == identifier), None
        )

    async def list_position_groups(self, **kwargs):
        return []
