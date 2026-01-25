import json
import sys
from pathlib import Path

reports_dir = Path("reports")
manifest_path = reports_dir / "data_manifest.js"

try:
    content = manifest_path.read_text(encoding="utf-8")
    prefix = "window.reportManifest = "
    suffix = ";"

    if content.strip().startswith(prefix):
        # Find the start of JSON list
        start_idx = content.find("[")
        # Find the last ]
        end_idx = content.rfind("]") + 1
        
        json_part = content[start_idx:end_idx]
        manifest = json.loads(json_part)
        
        dummy = {
            "id": "test_delete_me",
            "js_file": "test_delete_me.js",
            "meta": {"strategy": "test", "symbol": "TEST", "start": "2024-01-01", "end": "2024-01-02"},
            "summary": {"total_pnl": 0}
        }
        
        # Check if already exists
        manifest = [m for m in manifest if m["id"] != "test_delete_me"]
        manifest.insert(0, dummy)
        
        new_content = f"{prefix}{json.dumps(manifest, ensure_ascii=False, indent=2)}{suffix}"
        manifest_path.write_text(new_content, encoding="utf-8")
        
        (reports_dir / "test_delete_me.json").write_text("{}", encoding="utf-8")
        (reports_dir / "test_delete_me.js").write_text("", encoding="utf-8")
        print("Dummy report added")
    else:
        print("Invalid manifest format")
except Exception as e:
    print(f"Error: {e}")
