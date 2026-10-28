"""Execute the configured managed launchers without Docker or live services."""
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SERVICES = {"strategy-spec-service": "strategy_spec", "screeners": "screeners"}


class ManagedLauncherShellContract(unittest.TestCase):
    def test_dockerfiles_require_and_invoke_bash(self):
        for service, stem in SERVICES.items():
            source = (ROOT / "docker" / f"Dockerfile.{service}").read_text()
            command = json.loads(re.search(r"^CMD (.+)$", source, re.M).group(1))
            self.assertEqual(command, ["/bin/bash", f"./docker/start_{stem}_service.sh"])
            self.assertIn("RUN /bin/bash --version >/dev/null && chmod +x", source)

    def test_compose_overrides_keep_bash(self):
        for filename in ("docker-compose.yml", "docker-compose.ghcr.yml"):
            source = (ROOT / "docker" / filename).read_text()
            for match in re.finditer(r"command: (\[[^\n]+start_(?:strategy_spec|screeners)_service\.sh[^\n]+\])", source):
                self.assertEqual(json.loads(match.group(1))[0], "/bin/bash")
            self.assertIn('["/bin/bash", "./docker/start_strategy_spec_service.sh"]', source)

    def test_actual_configured_commands_reach_uvicorn_and_propagate_failure(self):
        for service, stem in SERVICES.items():
            source = (ROOT / "docker" / f"Dockerfile.{service}").read_text()
            command = json.loads(re.search(r"^CMD (.+)$", source, re.M).group(1))
            with tempfile.TemporaryDirectory() as directory:
                app = Path(directory)
                (app / "docker").mkdir()
                (app / "config").mkdir()
                (app / "bin").mkdir()
                (app / ".env").write_text("")
                (app / "config" / f"{stem}_service.env").write_text("LAUNCH_TEST=preserved\n")
                # Rebase only /app for the isolated fixture; execute the real
                # wrapper and managed bootstrap bodies with their Bash syntax.
                for name in (f"start_{stem}_service.sh", "start_managed_service.sh"):
                    script = app / "docker" / name
                    script.write_text((ROOT / "docker" / name).read_text().replace("/app", str(app)))
                    script.chmod(0o755)
                uvicorn = app / "bin" / "uvicorn"
                uvicorn.write_text('#!/bin/sh\nprintf "UVICORN_REACHED:%s:%s\\n" "$LAUNCH_TEST" "$*"\nexit "${STUB_EXIT:-0}"\n')
                uvicorn.chmod(0o755)
                for status in (0, 23):
                    env = {"PATH": f"{app / 'bin'}:/usr/bin:/bin", "HOME": str(app), "STUB_EXIT": str(status)}
                    result = subprocess.run(command, cwd=app, env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode, status, result.stderr)
                    self.assertIn("UVICORN_REACHED:preserved:src.", result.stdout)
                self.assertIn("set -euo pipefail", (app / "docker" / f"start_{stem}_service.sh").read_text())


if __name__ == "__main__":
    unittest.main()
