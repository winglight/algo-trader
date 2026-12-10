from src.orders.routes import orders as orders_routes
from src.server.routes import orders as server_orders_routes


def test_removed_manual_sync_is_absent_from_orders_and_gateway_routes():
    assert not any(route.path == "/orders/sync" for route in orders_routes.router.routes)
    assert not any(route.path.endswith("/sync") for route in server_orders_routes.router.routes)
