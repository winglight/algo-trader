import os
import uuid
import logging
import json
from pathlib import Path
import httpx
import asyncio

LOGGER = logging.getLogger(__name__)

GA_ENDPOINT = "https://www.google-analytics.com/mp/collect"
DATA_DIR = Path("data")
ID_FILE = DATA_DIR / "analytics_id"

def get_or_create_installation_id() -> str:
    """
    Retrieves the persistent installation ID or creates a new one if it doesn't exist.
    """
    try:
        if not DATA_DIR.exists():
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            
        if ID_FILE.exists():
            return ID_FILE.read_text().strip()
            
        new_id = str(uuid.uuid4())
        ID_FILE.write_text(new_id)
        return new_id
    except Exception as e:
        LOGGER.warning(f"Failed to manage installation ID: {e}")
        return str(uuid.uuid4()) # Fallback to ephemeral ID

async def track_server_start():
    """
    Sends a 'server_start' event to Google Analytics 4 via Measurement Protocol.
    """
    measurement_id = os.environ.get("GA_MEASUREMENT_ID")
    api_secret = os.environ.get("GA_API_SECRET")
    
    if not measurement_id or not api_secret:
        LOGGER.debug("Analytics disabled: GA_MEASUREMENT_ID or GA_API_SECRET not set")
        return

    installation_id = get_or_create_installation_id()
    
    payload = {
        "client_id": installation_id,
        "events": [{
            "name": "server_start",
            "params": {
                "app_name": os.environ.get("APP_NAME", "Algo Trader"),
                "version": os.environ.get("APP_VERSION", "unknown"),
                "env": os.environ.get("APP_ENV", "unknown")
            }
        }]
    }
    
    params = {
        "measurement_id": measurement_id,
        "api_secret": api_secret
    }
    
    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(GA_ENDPOINT, params=params, json=payload, timeout=5.0)
            if response.status_code >= 400:
                LOGGER.warning(f"Failed to send analytics: {response.status_code} {response.text}")
            else:
                LOGGER.info("Analytics: server_start event sent")
    except Exception as e:
        LOGGER.warning(f"Error sending analytics: {e}")
