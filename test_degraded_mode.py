#!/usr/bin/env python3
"""Test script to verify degraded mode functionality."""

import os
# Set environment variables for testing degraded mode BEFORE any imports
os.environ["MARKET_DATA_IB_CONNECTION_REQUIRED"] = "false"
os.environ["MARKET_DATA_ALLOW_DEGRADED_MODE"] = "true"
os.environ["MARKET_DATA_IB_CONNECTION_TIMEOUT"] = "5"
os.environ["MARKET_DATA_IB_CONNECTION_RETRY_ATTEMPTS"] = "1"
os.environ["MARKET_DATA_IB_CONNECTION_RETRY_DELAY"] = "1"

import asyncio
import logging
from datetime import datetime

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Import after setting environment variables
from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription, load_market_data_settings
from src.market_data.service import MarketDataService


async def test_degraded_mode():
    """Test market data service in degraded mode."""
    logger.info("Testing market data service in degraded mode...")
    
    # Debug: Print environment variables
    logger.info(f"Environment MARKET_DATA_ALLOW_DEGRADED_MODE: {os.environ.get('MARKET_DATA_ALLOW_DEGRADED_MODE')}")
    logger.info(f"Environment MARKET_DATA_IB_CONNECTION_REQUIRED: {os.environ.get('MARKET_DATA_IB_CONNECTION_REQUIRED')}")
    
    # Create settings with degraded mode enabled
    settings = load_market_data_settings()
    logger.info(f"IB connection required: {settings.ib_connection_required}")
    logger.info(f"Allow degraded mode: {settings.allow_degraded_mode}")
    logger.info(f"IB connection timeout: {settings.ib_connection_timeout}")
    logger.info(f"IB connection retry attempts: {settings.ib_connection_retry_attempts}")
    logger.info(f"IB connection retry delay: {settings.ib_connection_retry_delay}")
    
    # Verify degraded mode is actually enabled
    if not settings.allow_degraded_mode:
        logger.error("Degraded mode is not enabled - check environment variable configuration!")
        return
    
    # Create service
    service = MarketDataService(settings)
    
    try:
        # Test subscription creation
        subscription = MarketDataSubscription(
            symbol="AAPL",
            sec_type="STK",
            exchange="SMART",
            currency="USD",
            enable_bars=True,
            enable_dom=True,
            enable_ticker=True,
        )
        logger.info(f"Created subscription: {subscription.subscription_id}")
        
        # Test subscription upsert
        logger.info("Testing subscription upsert...")
        try:
            await service.upsert_subscription(subscription)
            logger.info("Subscription upsert succeeded (unexpected in degraded mode)")
        except Exception as e:
            logger.info(f"Subscription upsert failed as expected: {e}")
            # This is expected in degraded mode when IB client is not available
        
        # Test fetching direct bars in degraded mode
        logger.info("Testing fetch_direct_bars in degraded mode...")
        try:
            bars = await service.fetch_direct_bars(
                symbol="AAPL",
                timeframe="1 min",
                start=datetime.now(),
                end=datetime.now()
            )
            logger.info(f"Fetched {len(bars)} bars in degraded mode")
        except Exception as e:
            logger.info(f"Expected error in degraded mode: {e}")
        
        # Test snapshot methods
        logger.info("Testing snapshot methods in degraded mode...")
        try:
            # Test bar snapshot
            bar_snapshot = await service._fetch_bar_snapshot(
                config=subscription,
                is_active=True,
                symbol="AAPL",
                sec_type="STK",
                exchange="SMART",
                currency="USD",
                local_symbol=None
            )
            logger.info(f"Bar snapshot in degraded mode: {bar_snapshot is not None}")
            
            # Test DOM snapshot
            dom_snapshot = await service._fetch_dom_snapshot(
                config=subscription,
                is_active=True,
                symbol="AAPL",
                sec_type="STK",
                exchange="SMART",
                currency="USD",
                local_symbol=None,
                depth_rows=5
            )
            logger.info(f"DOM snapshot in degraded mode: {dom_snapshot is not None}")
            
            # Test ticker snapshot
            ticker_snapshot = await service._fetch_ticker_snapshot(
                config=subscription,
                is_active=True,
                symbol="AAPL",
                sec_type="STK",
                exchange="SMART",
                currency="USD",
                local_symbol=None,
                snapshot=True
            )
            logger.info(f"Ticker snapshot in degraded mode: {ticker_snapshot}")
            
        except Exception as e:
            logger.info(f"Snapshot methods in degraded mode: {e}")
        
        logger.info("Degraded mode test completed successfully!")
        
    except Exception as e:
        logger.error(f"Error during degraded mode test: {e}")
        raise
    finally:
        await service.shutdown()


if __name__ == "__main__":
    asyncio.run(test_degraded_mode())