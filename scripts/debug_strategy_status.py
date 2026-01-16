
import requests
import json
import sys

# Configuration
BASE_URL = "http://localhost:8104"  # Adjust if needed
API_PREFIX = "" # Removed /api/v1 based on curl test

def get_runtime(strategy_id):
    url = f"{BASE_URL}/strategies/{strategy_id}/runtime"
    try:
        response = requests.get(url)
        response.raise_for_status()
        return response.json()
    except requests.exceptions.RequestException as e:
        print(f"Error fetching runtime for {strategy_id}: {e}")
        return None

def main():
    # Force check specific IDs
    check_ids = [6] 
    
    results = {}
    for sid in check_ids:
        print(f"\n--- Checking Strategy {sid} ---")
        runtime = get_runtime(sid)
        if not runtime:
            print("No runtime data found.")
            continue
        
        # runtime is the API response
        # The actual runtime data is likely in 'snapshot' field based on previous output keys
        real_snapshot = runtime.get('snapshot', {})
        
        print(f"Strategy ID: {sid}")
        
        phases = real_snapshot.get('phases', [])
        print(f"Phases: {json.dumps(phases, indent=2)}")
        
        if 'data_push' in real_snapshot:
             print(f"Data Push: {json.dumps(real_snapshot['data_push'], indent=2)}")
        else:
             print("No data_push in snapshot")

        # Check for 'connected' string in any value
        s_snap = json.dumps(real_snapshot)
        if "connected" in s_snap.lower():
            print("Found 'connected' in snapshot data.")

if __name__ == "__main__":
    main()
