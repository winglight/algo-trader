from pathlib import Path

import yaml


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_local_watchdog_does_not_load_the_standalone_example_env() -> None:
    compose = yaml.safe_load(
        (PROJECT_ROOT / "docker" / "docker-compose.yml").read_text(encoding="utf-8")
    )

    watchdog = compose["services"]["service-watchdog"]

    env_files = [entry["path"] for entry in watchdog["env_file"]]

    assert env_files == ["../config/service_watchdog.env"]
    assert "../config/service_watchdog.env.example" not in env_files
