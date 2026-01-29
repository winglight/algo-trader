
import json
import sys
from pathlib import Path

def analyze_manifest():
    manifest_path = Path("reports/manifest.json")
    if not manifest_path.exists():
        print("Manifest not found")
        return

    try:
        with open(manifest_path, "r") as f:
            data = json.load(f)
    except Exception as e:
        print(f"Error loading manifest: {e}")
        return

    zero_win_rate = []
    high_sharpe = []

    for item in data:
        summary = item.get("summary", {})
        win_rate = summary.get("win_rate", 0)
        sharpe = summary.get("sharpe_ratio", 0)
        trade_count = summary.get("trade_count", 0)
        
        if win_rate == 0:
            zero_win_rate.append(item)
        
        if abs(sharpe) > 5:
            high_sharpe.append(item)

    print(f"Total reports: {len(data)}")
    print(f"Reports with 0% Win Rate: {len(zero_win_rate)}")
    for r in zero_win_rate[:5]:
        print(f"  - {r['strategy']} ({r['symbol']}): Trades={r['summary'].get('trade_count')}, Sharpe={r['summary'].get('sharpe_ratio')}")

    print(f"\nReports with |Sharpe| > 5: {len(high_sharpe)}")
    for r in high_sharpe[:5]:
        print(f"  - {r['strategy']} ({r['symbol']}): Trades={r['summary'].get('trade_count')}, Sharpe={r['summary'].get('sharpe_ratio')}, WinRate={r['summary'].get('win_rate')}")

if __name__ == "__main__":
    analyze_manifest()
