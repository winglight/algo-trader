from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]


def test_strategy_spec_compose_advertises_container_reachable_host() -> None:
    for relative_path in (
        "docker/docker-compose.yml",
        "docker/docker-compose.ghcr.yml",
    ):
        compose = (ROOT / relative_path).read_text(encoding="utf-8")
        match = re.search(
            r"(?ms)^  strategy-spec-service:\n(?P<body>.*?)(?=^  [\w-]+:\n|\Z)",
            compose,
        )

        assert match is not None, relative_path
        service = match.group("body")
        assert (
            "STRATEGY_SPEC_SERVICE_REGISTRY_HOST: strategy-spec-service" in service
        ), relative_path
