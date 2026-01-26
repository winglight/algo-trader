import asyncio
import httpx
import json
import sys

async def check_strategies():
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            # 1. Get list of strategies
            print("Fetching strategies list...")
            try:
                resp = await client.get("http://localhost:8104/strategies")
                resp.raise_for_status()
                data = resp.json()
            except Exception as e:
                print(f"Failed to fetch strategies list: {repr(e)}")
                return

            strategies = data.get('strategies', [])
            
            print(f"Found {len(strategies)} strategies.")
            
            # Filter for candle strategies (based on type or name)
            candle_types = [
                'mean_reversion', 
                'buy_the_dip', 
                'orb_dynamic', 
                'dynamic_orb_breakout',
                'brr_strategy', 
                'five_minute_momentum'
            ]
            
            for s in strategies:
                sid = str(s['id'])
                name = s['name']
                stype = s.get('type') or s.get('strategy_type') # try both
                
                # Determine status
                status = s.get('status')
                if status is None:
                    active = s.get('active')
                    if active is True:
                        status = "active"
                    elif active is False:
                        status = "inactive"
                    else:
                        status = "unknown"
                
                # Check if it's one of the target strategies
                is_candle = False
                if stype in candle_types:
                    is_candle = True
                
                if not is_candle:
                     # Also check by name just in case type is generic
                     if 'Candle' in name or 'Momentum' in name or 'Dip' in name or 'ORB' in name or 'BRR' in name or 'Reversion' in name:
                         is_candle = True
                
                if not is_candle:
                    continue
                
                print(f"\n--------------------------------------------------")
                print(f"Checking Strategy {sid}: {name} (Type: {stype}, Status: {status})")
                
                if status != "active":
                    print(f"  Skipping (not active)")
                    continue

                # 2. Get runtime state
                try:
                    runtime_resp = await client.get(f"http://localhost:8104/strategies/{sid}/runtime")
                    if runtime_resp.status_code == 200:
                        runtime = runtime_resp.json()
                        
                        snapshot = runtime.get('snapshot', {})
                        phases = snapshot.get('phases', [])
                        
                        # Debug: print keys of first phase
                        if isinstance(phases, list) and len(phases) > 0:
                            print(f"  Debug Phase Keys: {list(phases[0].keys())}")
                        
                        if isinstance(phases, dict):
                            iterator = phases.items()
                        elif isinstance(phases, list):
                            iterator = [(p.get('name') or p.get('phase', 'unknown'), p) for p in phases]
                        else:
                            print("  Unknown phases format")
                            continue

                        # Check subscription status specifically
                        print(f"  Phases Status:")
                        all_good = True
                        for phase_name, details in iterator:
                            p_status = details.get('status', 'unknown')
                            p_code = details.get('status_code', 'unknown')
                            print(f"    - {phase_name}: {p_status} ({p_code})")
                            
                            if p_code == 'awaiting_data':
                                all_good = False
                            
                        # Also check if there are any recent metrics/signals
                        metrics = snapshot.get('metrics', {})
                        # print(f"  Metrics: {json.dumps(metrics, indent=2)}")
                        
                    else:
                        print(f"  Failed to get runtime: {runtime_resp.status_code} - {runtime_resp.text}")
                except Exception as e:
                    print(f"  Error getting runtime: {repr(e)}")

        except Exception as e:
            print(f"Error checking strategies: {repr(e)}")

if __name__ == "__main__":
    asyncio.run(check_strategies())
