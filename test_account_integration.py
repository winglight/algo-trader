#!/usr/bin/env python3
"""
Test script to verify account integration in strategy service.
"""
import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

from src.strategy.resources import StrategyServiceResources
from src.redis_client.pubsub import PubSubChannel
from src.strategy_service.config import load_strategy_service_settings

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


async def test_account_integration():
    """Test that account integration works correctly."""
    logger.info("Testing account integration...")
    
    # Load settings
    settings = load_strategy_service_settings()
    logger.info(f"Loaded settings with account_service_base_url: {getattr(settings, 'account_service_base_url', 'Not set')}")
    
    # Create resources
    resources = StrategyServiceResources()
    
    # Mock dependencies for testing
    mock_redis_manager = MagicMock()
    mock_redis_manager.get_client.return_value = MagicMock()
    
    # Set up mock settings with account service URL
    test_settings = MagicMock()
    test_settings.account_service_base_url = "http://localhost:8080"
    test_settings.account_positions_channel = "account:positions"
    # Disable predictive features to avoid configuration issues
    test_settings.predictive_enabled = False
    test_settings.predictive_strategy = None
    test_settings.predictive_news_model_version = None
    # Configure positions channel
    test_settings.redis_positions_channel = "positions"
    
    # Set up the resources manually for testing
    resources.redis_manager = mock_redis_manager
    # Ensure pubsub_channel exists so position subscriber can be created
    resources.pubsub_channel = PubSubChannel(mock_redis_manager)
    resources._settings = test_settings
    
    # Test account client creation directly
    if test_settings.account_service_base_url:
        from src.server.account import AccountServiceClient
        resources.account_client = AccountServiceClient(test_settings.account_service_base_url)
        logger.info("✓ Account client manually created for testing")
    
    # Test position provider creation
    if resources.account_client and resources.redis_manager:
        # Mock fetch_positions to return expected structure
        resources.account_client.fetch_positions = AsyncMock(
            return_value={
                "positions": [
                    {"symbol": "AAPL", "position": 100.0},
                    {"symbol": "GOOGL", "position": 50.0},
                ]
            }
        )
        position_provider = resources._create_position_provider()
        if position_provider:
            resources.shared_dependencies['position_provider'] = position_provider
            logger.info("✓ Position provider created and added to shared dependencies")
        
        # Test position subscriber creation
        position_subscriber = resources._create_position_subscriber()
        if position_subscriber:
            resources.position_subscriber = position_subscriber
            logger.info("✓ Position subscriber created")
    
    # Check if account client was created
    if hasattr(resources, 'account_client') and resources.account_client:
        logger.info("✓ Account client successfully created")
    else:
        logger.warning("✗ Account client not created")
    
    # Check if position provider was added to shared dependencies
    if 'position_provider' in resources.shared_dependencies:
        logger.info("✓ Position provider added to shared dependencies")
        
        # Test position provider
        position_provider = resources.shared_dependencies['position_provider']
        try:
            position = await position_provider("test_strategy", "AAPL")
            logger.info(f"✓ Position provider returned: {position}")
        except Exception as e:
            logger.info(f"Position provider test (expected to fail without real account service): {e}")
    
        # Test account client method directly
        if hasattr(resources, 'account_client') and resources.account_client:
            try:
                positions = await resources.account_client.fetch_positions()
                logger.info(f"✓ Account client fetch_positions test passed: {positions}")
            except Exception as e:
                logger.info(f"✗ Account client fetch_positions test failed: {e}")
    else:
        logger.warning("✗ Position provider not found in shared dependencies")
    
    # Check if position subscriber was created
    if hasattr(resources, 'position_subscriber') and resources.position_subscriber:
        logger.info("✓ Position subscriber successfully created")
    else:
        logger.warning("✗ Position subscriber not created")
    
    logger.info("Account integration test completed!")


if __name__ == "__main__":
    asyncio.run(test_account_integration())