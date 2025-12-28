import pytest
from unittest.mock import MagicMock, AsyncMock
from fastapi import Request, HTTPException, status
from starlette.datastructures import State
from fastapi.responses import JSONResponse
import json

from src.strategy.routes import resync_strategy_subscription
from src.strategy.resources import StrategyServiceResources, StrategySubscriptionDemand
from src.strategy.resources import StrategyMarketDataCoordinator
from src.strategy.base import BaseStrategy, StrategyManager
from src.strategy.repository import StrategyRecord

@pytest.mark.asyncio
async def test_resync_strategy_subscription_re_ensure_success():
    # Setup mocks
    mock_request = MagicMock(spec=Request)
    mock_app = MagicMock()
    # mock_state = MagicMock(spec=State) # Removing spec to avoid potential issues with getattr
    mock_state = MagicMock()
    mock_request.app = mock_app
    mock_app.state = mock_state

    mock_repository = AsyncMock()
    mock_resources = MagicMock(spec=StrategyServiceResources)
    mock_coordinator = AsyncMock(spec=StrategyMarketDataCoordinator)
    mock_manager = MagicMock(spec=StrategyManager)
    
    # Wire up resources
    mock_state.strategy_repository = mock_repository
    mock_state.strategy_resources = mock_resources
    mock_resources.subscription_coordinator = mock_coordinator
    mock_resources.manager = mock_manager

    # Setup Strategy Record
    strategy_id = 123
    strategy_name = "test_strategy"
    mock_record = MagicMock(spec=StrategyRecord)
    mock_record.id = strategy_id
    mock_record.name = strategy_name
    mock_repository.get_record = AsyncMock(return_value=mock_record)

    # Setup Strategy
    mock_strategy = MagicMock(spec=BaseStrategy)
    mock_strategy.active = True
    mock_manager.get.return_value = mock_strategy

    # Setup Coordinator behavior
    # refresh_subscription returns False (simulating failure or not found)
    mock_coordinator.refresh_subscription = AsyncMock(return_value=False)
    
    # ensure returns success
    mock_ensure_outcome = MagicMock()
    mock_ensure_outcome.success = True
    mock_coordinator.ensure = AsyncMock(return_value=mock_ensure_outcome)

    # Setup derive_subscription_target
    mock_demand = MagicMock(spec=StrategySubscriptionDemand)
    mock_resources.derive_subscription_target.return_value = mock_demand
    
    # Setup _strategy_metadata_payload (private method access in routes)
    mock_resources._strategy_metadata_payload.return_value = {}

    # Execute
    response = await resync_strategy_subscription(strategy_id, mock_request)

    # Assertions
    assert response["refreshed"] is True
    assert response["message"] == "Subscription re-ensured successfully"
    
    mock_repository.get_record.assert_called_once_with(strategy_id)
    mock_coordinator.refresh_subscription.assert_called_once_with(strategy_name)
    mock_manager.get.assert_called_once_with(strategy_name)
    mock_resources.derive_subscription_target.assert_called_once_with(mock_strategy)
    mock_coordinator.ensure.assert_called_once()

@pytest.mark.asyncio
async def test_resync_strategy_subscription_re_ensure_failure():
    # Setup mocks (similar to above)
    mock_request = MagicMock(spec=Request)
    mock_app = MagicMock()
    # mock_state = MagicMock(spec=State)
    mock_state = MagicMock()
    mock_request.app = mock_app
    mock_app.state = mock_state

    mock_repository = AsyncMock()
    mock_resources = MagicMock(spec=StrategyServiceResources)
    mock_coordinator = AsyncMock(spec=StrategyMarketDataCoordinator)
    mock_manager = MagicMock(spec=StrategyManager)
    
    mock_state.strategy_repository = mock_repository
    mock_state.strategy_resources = mock_resources
    mock_resources.subscription_coordinator = mock_coordinator
    mock_resources.manager = mock_manager

    strategy_id = 123
    strategy_name = "test_strategy"
    mock_record = MagicMock(spec=StrategyRecord)
    mock_record.id = strategy_id
    mock_record.name = strategy_name
    mock_repository.get_record = AsyncMock(return_value=mock_record)

    mock_strategy = MagicMock(spec=BaseStrategy)
    mock_strategy.active = True
    mock_manager.get.return_value = mock_strategy

    mock_coordinator.refresh_subscription = AsyncMock(return_value=False)
    
    # ensure returns failure
    mock_ensure_outcome = MagicMock()
    mock_ensure_outcome.success = False
    mock_ensure_outcome.message = "Ensure failed reason"
    mock_coordinator.ensure = AsyncMock(return_value=mock_ensure_outcome)

    mock_demand = MagicMock(spec=StrategySubscriptionDemand)
    mock_resources.derive_subscription_target.return_value = mock_demand
    mock_resources._strategy_metadata_payload.return_value = {}

    # Execute
    response = await resync_strategy_subscription(strategy_id, mock_request)

    # Assertions for 503 response
    assert isinstance(response, JSONResponse)
    assert response.status_code == 503
    content = json.loads(response.body)
    assert content["refreshed"] is False
    assert "Subscription coordinator declined refresh request" in content["message"]
    assert "Ensure failed: Ensure failed reason" in content["message"]
