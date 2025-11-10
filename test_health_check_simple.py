#!/usr/bin/env python3
"""Simple test script to verify periodic health check functionality."""

import sys
import os

# Add the project root to the Python path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

def test_health_check_parameter_definitions():
    """Test that health check interval parameter is properly configured."""
    from src.strategies.candle import CandleStrategy
    
    strategy = CandleStrategy(name="test_candle")
    
    definitions = strategy.get_parameter_definitions()
    
    print("Health check interval parameter:")
    print(f"  Type: {definitions['health_check_interval']['type']}")
    print(f"  Default: {definitions['health_check_interval']['default']}")
    print(f"  Min: {definitions['health_check_interval']['min']}")
    print(f"  Max: {definitions['health_check_interval']['max']}")
    print(f"  Description: {definitions['health_check_interval']['description']}")
    
    assert definitions["health_check_interval"]["type"] == "float"
    assert definitions["health_check_interval"]["default"] == 30.0
    assert definitions["health_check_interval"]["min"] == 10.0
    assert definitions["health_check_interval"]["max"] == 3600.0
    assert "Health check interval" in definitions["health_check_interval"]["description"]
    
    print("✓ Parameter definitions test passed")

def test_health_check_post_init():
    """Test that health check interval is properly set in __post_init__."""
    from src.strategies.candle import CandleStrategy
    
    strategy = CandleStrategy(name="test_candle", health_check_interval=45.0)
    
    print(f"Post init test: {strategy.health_check_interval}")
    assert strategy.health_check_interval == 45.0
    print("✓ Post init test passed")

def test_health_check_minimum_enforcement():
    """Test that health check interval enforces minimum value."""
    from src.strategies.candle import CandleStrategy
    
    strategy = CandleStrategy(name="test_candle", health_check_interval=5.0)
    
    print(f"Minimum enforcement test: {strategy.health_check_interval}")
    assert strategy.health_check_interval == 10.0  # Should be clamped to minimum
    print("✓ Minimum enforcement test passed")

def test_health_check_normalisation():
    """Test that health check interval is properly normalized."""
    from src.strategies.candle import CandleStrategy
    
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
    
    print("✓ Normalisation test passed")

def test_health_check_enabled_default():
    """Test that health check is enabled by default."""
    from src.strategies.candle import CandleStrategy
    
    strategy = CandleStrategy(name="test_candle")
    
    assert strategy._health_check_enabled is True
    print("✓ Health check enabled default test passed")

def main():
    """Run all tests."""
    try:
        test_health_check_parameter_definitions()
        test_health_check_post_init()
        test_health_check_minimum_enforcement()
        test_health_check_normalisation()
        test_health_check_enabled_default()
        
        print("\n🎉 All tests passed! Periodic health check implementation is working correctly.")
        return 0
        
    except Exception as e:
        print(f"\n❌ Test failed: {e}")
        import traceback
        traceback.print_exc()
        return 1

if __name__ == "__main__":
    sys.exit(main())