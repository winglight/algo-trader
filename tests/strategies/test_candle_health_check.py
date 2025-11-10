"""Tests for periodic health check functionality in Candle strategy."""

import asyncio
from unittest.mock import Mock, patch, MagicMock
import pytest
from src.strategies.candle import CandleStrategy


class TestCandleHealthCheck:
    """Test periodic health check functionality."""

    def test_health_check_interval_parameter(self):
        """Test that health check interval parameter is properly configured."""
        strategy = CandleStrategy(name="test_candle")
        
        definitions = strategy.get_parameter_definitions()
        
        assert "health_check_interval" in definitions
        assert definitions["health_check_interval"]["type"] == "float"
        assert definitions["health_check_interval"]["default"] == 30.0
        assert definitions["health_check_interval"]["min"] == 10.0
        assert definitions["health_check_interval"]["max"] == 3600.0
        assert "Health check interval" in definitions["health_check_interval"]["description"]

    def test_health_check_interval_post_init(self):
        """Test that health check interval is properly set in __post_init__."""
        strategy = CandleStrategy(name="test_candle", health_check_interval=45.0)
        
        assert strategy.health_check_interval == 45.0

    def test_health_check_interval_minimum_enforcement(self):
        """Test that health check interval enforces minimum value."""
        strategy = CandleStrategy(name="test_candle", health_check_interval=5.0)
        
        assert strategy.health_check_interval == 10.0  # Should be clamped to minimum

    @pytest.mark.asyncio
    async def test_periodic_health_check_scheduling(self):
        """Test that periodic health check is scheduled during start."""
        strategy = CandleStrategy(
            name="test_candle",
            symbol="BTCUSDT",
            interval="1m",
            health_check_interval=1.0  # 1 second for testing
        )
        
        # Mock the dependencies and methods
        strategy._data_layer_manager = Mock()
        strategy._ensure_unified_subscription = Mock()
        strategy._check_bar_stream_health = Mock()
        strategy._schedule_coroutine = Mock()
        
        # Mock the parent start method to return True
        with patch('src.strategies.base.Strategy.start', return_value=True):
            result = strategy.start()
            
        assert result is True
        
        # Verify that periodic health check was scheduled
        strategy._schedule_coroutine.assert_called()
        
        # Get the scheduled coroutine
        scheduled_coro = strategy._schedule_coroutine.call_args[0][0]
        assert scheduled_coro is not None

    @pytest.mark.asyncio
    async def test_periodic_health_check_cancellation(self):
        """Test that periodic health check is cancelled on stop."""
        strategy = CandleStrategy(name="test_candle")
        
        # Create a mock task
        mock_task = Mock()
        mock_task.cancel = Mock()
        mock_task.done = Mock(return_value=False)
        strategy._health_check_task = mock_task
        
        # Mock parent stop method
        with patch('src.strategies.base.Strategy.stop', return_value=True):
            strategy.stop()
        
        # Verify task was cancelled
        mock_task.cancel.assert_called_once()

    def test_health_check_normalisation(self):
        """Test that health check interval is properly normalized."""
        strategy = CandleStrategy(name="test_candle")
        
        # Test normal value
        result = strategy._normalise_parameter_value("health_check_interval", 30.0)
        assert result == 30.0
        
        # Test value below minimum
        result = strategy._normalise_parameter_value("health_check_interval", 5.0)
        assert result == 10.0
        
        # Test value above maximum
        result = strategy._normalise_parameter_value("health_check_interval", 4000.0)
        assert result == 3600.0

    @pytest.mark.asyncio
    async def test_periodic_health_check_execution(self):
        """Test that periodic health check actually executes the health check."""
        strategy = CandleStrategy(name="test_candle")
        
        # Mock _check_bar_stream_health
        strategy._check_bar_stream_health = Mock()
        strategy._health_check_enabled = True
        
        # Test the periodic function
        await strategy._schedule_periodic_health_check()
        
        # Wait a bit to see if it gets called
        await asyncio.sleep(0.1)
        
        # Cancel the task
        if strategy._health_check_task:
            strategy._health_check_task.cancel()
            try:
                await strategy._health_check_task
            except asyncio.CancelledError:
                pass
        
        # Verify health check was called at least once
        strategy._check_bar_stream_health.assert_called()

    def test_health_check_enabled_default(self):
        """Test that health check is enabled by default."""
        strategy = CandleStrategy(name="test_candle")
        
        assert strategy._health_check_enabled is True