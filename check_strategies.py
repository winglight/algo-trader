import requests
import json

ids = [8, 7, 6, 5, 4, 3]
results = []

for sid in ids:
    try:
        url = f"http://localhost:8000/strategies/{sid}/runtime"
        resp = requests.get(url)
        data = resp.json()
        name = data.get("name")
        phases = data.get("snapshot", {}).get("phases", [])
        
        sub = next((p for p in phases if p["name"] == "subscription"), {})
        agg = next((p for p in phases if p["name"] == "aggregation"), {})
        disp = next((p for p in phases if p["name"] == "dispatch"), {})
        sig = next((p for p in phases if p["name"] == "signal_generation"), {})
        
        results.append({
            "id": sid,
            "name": name,
            "subscription": sub.get("status"),
            "sub_channel": sub.get("metrics", {}).get("subscription_channel"),
            "aggregation": agg.get("status_code"),
            "dispatch": disp.get("status_code"),
            "signals": sig.get("status_code"),
            "last_heartbeat": sub.get("metrics", {}).get("last_heartbeat")
        })
    except Exception as e:
        results.append({"id": sid, "error": str(e)})

print(json.dumps(results, indent=2))
