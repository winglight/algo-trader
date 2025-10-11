import asyncio

from src.strategy.templates import DomMomentumStrategy, MeanReversionStrategy


def test_dom_momentum_strategy_generates_signal():
    strategy = DomMomentumStrategy(name="dom-test")

    async def scenario():
        await strategy.on_market_event({"bid_volume": 300, "ask_volume": 50})
        return await strategy.generate_orders()

    orders = asyncio.run(scenario())
    assert len(orders) == 1
    order = orders[0]
    assert order["side"] == "BUY"
    assert order["reason"] == "dom-pressure"


def test_mean_reversion_strategy_generates_orders():
    strategy = MeanReversionStrategy(name="mean-test")

    async def scenario():
        for price in range(100, 140):
            await strategy.on_market_event({"price": float(price)})
        await strategy.on_market_event({"price": 160.0})
        first = await strategy.generate_orders()
        await strategy.on_market_event({"price": 120.0})
        second = await strategy.generate_orders()
        return first, second

    entry_orders, exit_orders = asyncio.run(scenario())
    assert entry_orders, "expected entry order"
    assert exit_orders, "expected exit order"
    assert entry_orders[0]["side"] in {"BUY", "SELL"}
    assert exit_orders[0]["reason"].startswith("mean-reversion-exit")
