#!/usr/bin/env python3
"""
Debug script to analyze Candle Strategy status.
Checks logs for common issues (Breaker Tripped, Cooldowns) and verifies Redis data flow.
"""

import os
import sys
import re
import glob
from datetime import datetime, timedelta
import json
import asyncio

# Try to import optional dependencies
try:
    import redis.asyncio as redis
except ImportError:
    redis = None

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

# ------------------------------------------------------------------------------
# Configuration
# ------------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(BASE_DIR, "logs")
ENV_FILE = os.path.join(BASE_DIR, ".env")

ERROR_PATTERNS = [
    (r"Breaker tripped", "CRITICAL: Max loss streak reached. Strategy stopped trading."),
    (r"Loss breaker active", "CRITICAL: Strategy is in breaker tripped state."),
    (r"Order suppressed by cooldown guard", "WARNING: Signals blocked by cooldown/frequency limit."),
    (r"Incoming bar symbol mismatch", "WARNING: Data feed symbol does not match strategy symbol."),
    (r"Candle event missing interval metadata", "ERROR: Malformed market data (missing interval)."),
    (r"Bar in future", "WARNING: Data timestamp is in the future (Time drift issue)."),
    (r"interval_mismatch", "WARNING: Received bar interval does not match strategy subscription."),
    (r"strategy.candle.closed_summary", "INFO: Candle aggregation is working (summary logs found)."),
]

# ------------------------------------------------------------------------------
# Log Analysis
# ------------------------------------------------------------------------------
def analyze_logs():
    print(f"[*] Analyzing logs in {LOG_DIR} (Last 30 minutes)...")
    
    if not os.path.exists(LOG_DIR):
        print(f"[!] Log directory not found: {LOG_DIR}")
        return

    log_files = glob.glob(os.path.join(LOG_DIR, "**", "*.log"), recursive=True)
    # Also check root logs dir for backward compatibility or misconfiguration
    log_files.extend(glob.glob(os.path.join(LOG_DIR, "*.log")))
    log_files = list(set(log_files)) # Deduplicate
    
    if not log_files:
        print("[!] No log files found.")
        return

    # Sort by modification time
    log_files.sort(key=os.path.getmtime, reverse=True)
    
    found_issues = False
    now = datetime.now()
    
    for log_file in log_files:
        # Skip if file hasn't been modified in the last 30 minutes
        try:
            mtime = datetime.fromtimestamp(os.path.getmtime(log_file))
            if (now - mtime).total_seconds() > 1800:
                continue
        except OSError:
            continue

        print(f"  -> Checking {os.path.basename(log_file)}...")
        try:
            with open(log_file, 'r', encoding='utf-8', errors='ignore') as f:
                # Read last 2000 lines
                lines = f.readlines()[-2000:]
                
                for line in lines:
                    # Check timestamp in line if possible
                    # Example format: "timestamp": "2026-01-16T13:10:23..."
                    # Or standard: 2026-01-16 13:10:23...
                    
                    # Simple filter: if line doesn't contain today's date prefix, likely old or not timestamped
                    # But we want to be generous.
                    
                    # Check for errors
                    for pattern, description in ERROR_PATTERNS:
                        if re.search(pattern, line):
                            timestamp = line.split(" ")[0] if len(line) > 20 else "Unknown Time"
                            # Try to extract ISO timestamp
                            iso_match = re.search(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}', line)
                            if iso_match:
                                ts_str = iso_match.group(0)
                                try:
                                    ts_dt = datetime.fromisoformat(ts_str)
                                    # Assuming UTC in logs, but naive comparison if no tz
                                    # If log is UTC+0 and now is local... it's tricky.
                                    # Let's just print it for now, user can judge.
                                    pass
                                except ValueError:
                                    pass
                            
                            print(f"     [FOUND] {description}")
                            print(f"             Line: {line.strip()[:150]}...")
                            found_issues = True
        except Exception as e:
            print(f"     [!] Error reading file: {e}")

    if not found_issues:
        print("[OK] No critical strategy errors found in recent logs.")
    else:
        print("\n[!] Issues found! See above for details.")

# ------------------------------------------------------------------------------
# Redis Check
# ------------------------------------------------------------------------------
async def check_redis():
    print("\n[*] Checking Redis connection and channels...")
    
    if redis is None:
        print("[!] 'redis' package not installed. Skipping Redis check.")
        return

    if load_dotenv and os.path.exists(ENV_FILE):
        load_dotenv(ENV_FILE)
    
    redis_url = os.environ.get("REDIS_URL")
    if not redis_url:
        print("[!] REDIS_URL not found in environment variables.")
        # Fallback to localhost default
        redis_url = "redis://localhost:6379/0"
        print(f"    -> Trying default: {redis_url}")

    try:
        client = redis.from_url(redis_url, decode_responses=True)
        await client.ping()
        print("  -> Redis connection successful.")
        
        # Check active channels
        channels = await client.pubsub_channels("market.bar*")
        if channels:
            print(f"  -> Active Market Bar Channels ({len(channels)}):")
            for ch in channels[:5]:
                print(f"     - {ch}")
            if len(channels) > 5:
                print("     - ...")
        else:
            print("  [!] No active 'market.bar*' channels found. Is Market Data Service running?")
            
        await client.aclose()
        
    except Exception as e:
        print(f"  [!] Redis connection failed: {e}")

# ------------------------------------------------------------------------------
# Main
# ------------------------------------------------------------------------------
def main():
    print("=== Candle Strategy Debug Tool ===\n")
    analyze_logs()
    
    if redis:
        try:
            asyncio.run(check_redis())
        except KeyboardInterrupt:
            pass
    
    print("\n=== Diagnosis Complete ===")
    print("Potential Root Causes for 'No Signal':")
    print("1. Breaker Tripped: Check if 'Max loss streak' was reached (default 3).")
    print("2. Cooldown Active: Check 'signal_frequency_seconds' setting.")
    print("3. Data Missing: Verify Redis channels exist and timestamps are correct.")
    print("4. Time Drift: Check if system time matches data timestamps.")

if __name__ == "__main__":
    main()
