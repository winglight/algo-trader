
import asyncio
import sys
from pathlib import Path
from datetime import datetime, timezone

# Ensure project root is on sys.path
sys.path.insert(0, ".")

from src.market_data.storage import HistoricalDataProvider, LocalDataIndexer

async def main():
    base_path = Path("data/market-data")
    if not base_path.exists():
        print(f"Base path {base_path} does not exist.")
        return

    indexer = LocalDataIndexer(base_path)
    print("Scanning for MNQ bar_1m data...")
    files = await indexer.get_ranges("MNQ", "bar_1m", refresh=True)
    
    if not files:
        print("No files found for MNQ bar_1m.")
        return

    print(f"Found {len(files)} files.")
    
    total_size = 0
    min_start = None
    max_end = None
    
    files.sort(key=lambda x: x.start if x.start else datetime.min.replace(tzinfo=timezone.utc))

    for f in files:
        start_str = f.start.isoformat() if f.start else "Unknown"
        end_str = f.end.isoformat() if f.end else "Unknown"
        print(f"  {f.path.name}: {start_str} -> {end_str} ({f.size_bytes} bytes)")
        total_size += f.size_bytes
        
        if f.start:
            if min_start is None or f.start < min_start:
                min_start = f.start
        if f.end:
            if max_end is None or f.end > max_end:
                max_end = f.end

    print("-" * 40)
    print(f"Total Size: {total_size / 1024 / 1024:.2f} MB")
    if min_start and max_end:
        print(f"Overall Range: {min_start.isoformat()} -> {max_end.isoformat()}")
    else:
        print("Could not determine overall range.")

if __name__ == "__main__":
    asyncio.run(main())
