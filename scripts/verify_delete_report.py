import sys
import os
from pathlib import Path

# Add project root to sys.path
project_root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(project_root))

print(f"Project root: {project_root}")

try:
    from src.server.routes.reports import router
except ImportError as e:
    print(f"ImportError: {e}")
    sys.exit(1)

from fastapi import FastAPI
from fastapi.testclient import TestClient

app = FastAPI()
app.include_router(router)

client = TestClient(app)

def test_delete():
    print("Verifying report deletion...")
    
    response = client.delete("/api/reports/test_delete_me")
    if response.status_code == 204:
        print("Success: API returned 204")
    else:
        print(f"Failed: API returned {response.status_code} {response.text}")
        sys.exit(1)
        
    # Check files
    reports_dir = project_root / "reports"
    if (reports_dir / "test_delete_me.js").exists():
        print("Failed: .js file still exists")
        sys.exit(1)
    if (reports_dir / "test_delete_me.json").exists():
        print("Failed: .json file still exists")
        sys.exit(1)
        
    # Check manifest
    manifest_path = reports_dir / "data_manifest.js"
    content = manifest_path.read_text()
    if "test_delete_me" in content:
        print("Failed: manifest still contains test_delete_me")
        sys.exit(1)
        
    print("Verification passed!")

if __name__ == "__main__":
    test_delete()
