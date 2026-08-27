import os
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]


def test_one_line_installer_explains_how_to_pass_update() -> None:
    installer = (ROOT / "public" / "scripts" / "install.sh").read_text(encoding="utf-8")

    assert "Rerun the one-line installer with this suffix appended: installer --update" in installer
    assert (
        "bash -c \"$(curl -fsSL "
        "https://raw.githubusercontent.com/winglight/algo-trader-ib/main/scripts/install.sh)\" "
        "installer --update"
    ) in installer


def test_public_release_update_confirmation_defaults_to_yes() -> None:
    installer = (ROOT / "public" / "scripts" / "install.sh").read_text(encoding="utf-8")

    assert "Download the latest public release and keep local configuration? [Y/n]: " in installer
    assert '\"\"|y|yes)' in installer


def test_public_update_refreshes_official_strategies_and_preserves_custom_files(
    tmp_path: Path,
) -> None:
    installer_path = ROOT / "public" / "scripts" / "install.sh"
    installer = installer_path.read_text(encoding="utf-8")
    function_prefix = installer.split("\nprompt_install_dir\n", 1)[0]

    install_dir = tmp_path / "runtime"
    extracted = tmp_path / "release"
    env_backup = tmp_path / "env-backup"
    env_manifest = tmp_path / "env-manifest"
    runtime_backup = tmp_path / "runtime-backup"
    for path in (install_dir / "strategies", install_dir / "data", extracted / "strategies", env_backup, runtime_backup):
        path.mkdir(parents=True, exist_ok=True)
    env_manifest.write_text("", encoding="utf-8")

    (install_dir / "strategies" / "templates.py").write_text("old managed\n", encoding="utf-8")
    (install_dir / "strategies" / "custom_alpha.py").write_text("custom\n", encoding="utf-8")
    (extracted / "strategies" / "templates.py").write_text("new managed\n", encoding="utf-8")

    script = (
        function_prefix
        + "\nrun_as_root() { \"$@\"; }\nreplace_install_dir_contents "
        + "\"$TEST_EXTRACTED\" \"$TEST_ENV_BACKUP\" \"$TEST_ENV_MANIFEST\" \"$TEST_RUNTIME_BACKUP\"\n"
    )
    env = {
        **os.environ,
        "ATI_INSTALL_DIR": str(install_dir),
        "TEST_EXTRACTED": str(extracted),
        "TEST_ENV_BACKUP": str(env_backup),
        "TEST_ENV_MANIFEST": str(env_manifest),
        "TEST_RUNTIME_BACKUP": str(runtime_backup),
    }
    subprocess.run(
        ["bash", "-c", script, "installer-test", "--update"],
        check=True,
        env=env,
        cwd=ROOT,
    )

    assert (install_dir / "strategies" / "templates.py").read_text(encoding="utf-8") == "new managed\n"
    assert (install_dir / "strategies" / "custom_alpha.py").read_text(encoding="utf-8") == "custom\n"
    backups = list((install_dir / "data" / "strategy-backups").glob("update-*/templates.py"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "old managed\n"
    assert not any(runtime_backup.iterdir())


def test_container_update_confirmation_is_explicit_and_defaults_to_yes() -> None:
    setup = (ROOT / "public" / "setup_and_run.sh").read_text(encoding="utf-8")

    assert "Update actions:" in setup
    assert "1. Back up MariaDB before changing the running installation." in setup
    assert "2. Pull the latest GHCR container images." in setup
    assert "3. Install only the selected Adapter plugins into persistent local storage." in setup
    assert "4. Recreate the local containers with the updated images and plugins." in setup
    assert 'CONFIRM_PROMPT="Proceed with the MariaDB backup, plugin installation, and container update?"' in setup
    assert "CONFIRM_DEFAULT=yes" in setup
    assert 'prompt_yes_no "$CONFIRM_PROMPT" "$CONFIRM_DEFAULT"' in setup


def test_public_update_preserves_existing_admin_username() -> None:
    setup = (ROOT / "public" / "setup_and_run.sh").read_text(encoding="utf-8")

    assert 'CURRENT_ADMIN_USERNAME="$(read_env_value "${ROOT_DIR}/.env" ADMIN_USERNAME)"' in setup
    assert 'CURRENT_ADMIN_USERNAME="${CURRENT_ADMIN_USERNAME:-ati-local-user}"' in setup
    assert 'env_set_quoted "$ROOT_CANDIDATE" ADMIN_USERNAME "$CURRENT_ADMIN_USERNAME"' in setup
    assert 'echo "  username: ${CURRENT_ADMIN_USERNAME}"' in setup
    assert 'env_set "$ROOT_CANDIDATE" ADMIN_USERNAME ati-local-user' not in setup


def test_public_installer_uses_the_published_broker_runner_image() -> None:
    setup = (ROOT / "public" / "setup_and_run.sh").read_text(encoding="utf-8")

    assert 'broker_runner_image="ghcr.io/winglight/algo-trader/broker-runner-service:${tag}"' in setup
    assert 'env_set "$ROOT_CANDIDATE" BROKER_RUNNER_IMAGE "$broker_runner_image"' in setup
    assert "services+=(broker-runner-service)" in setup
    assert 'docker compose -f docker-compose.yml pull "${services[@]}"' in setup
    assert "pull --ignore-pull-failures" not in setup
    assert "prepare_selected_adapter_plugins" in setup
    assert "data/broker-plugins" in setup
    assert "ati-local/broker-runner" not in setup
    assert "docker build" not in setup
    assert 'docker pull "$broker_runner_image"' in setup
    assert "docker run --rm --pull=never" in setup
    assert "validate_public_image_reference \"$broker_runner_image\" broker-runner-service" in setup
    assert "validate_public_image_reference \"$frontend_image\" frontend" in setup
    assert 'if [ "$UPDATE_MODE" = "1" ]; then' in setup
    assert "docker compose -f docker-compose.yml up -d --force-recreate" in setup


def test_public_installer_shows_non_password_credential_input() -> None:
    setup = (ROOT / "public" / "setup_and_run.sh").read_text(encoding="utf-8")

    assert 'prompt_masked_value "IBKR Paper username" "$CURRENT_IB_USER"' in setup
    assert 'prompt_masked_value "Alpaca Paper API key ID" "$CURRENT_ALPACA_KEY"' in setup
    assert 'prompt_masked_value "OKX Demo API key" "$CURRENT_OKX_KEY"' in setup
    assert 'env_set_quoted "$MIDDLE_CANDIDATE" TWS_USERID "$IB_USER"' in setup
    assert 'env_set_quoted "$ROOT_CANDIDATE" BROKER_RUNNER_ALPACA_API_KEY_ID "$ALPACA_KEY"' in setup
    assert 'env_set "$ROOT_CANDIDATE" BROKER_RUNNER_PROFILE_REGISTRY_ENABLED true' in setup
    assert "--enabled-adapters sim[,ibkr_paper][,alpaca_paper][,ccxt_crypto]" in setup
    assert 'ccxt_crypto) echo "  ${index}) OKX Demo Spot + USDT Perpetual (CCXT)"' in setup
    assert 'BROKER_RUNNER_CCXT_CRYPTO_PUBLIC_DATA_ENABLED' not in setup
    assert 'env_set_quoted "$ROOT_CANDIDATE" BROKER_RUNNER_PROFILE_REGISTRY_ENABLED' not in setup
    assert 'resolve_secret "$CURRENT_IB_PASSWORD"' in setup
    assert 'resolve_secret "$CURRENT_ALPACA_SECRET"' in setup
    assert 'resolve_secret "$CURRENT_OKX_SECRET"' in setup
    assert 'resolve_secret "$CURRENT_OKX_PASSPHRASE"' in setup


def test_installer_masks_existing_username_and_key_defaults_without_losing_values() -> None:
    script = """
source "$INSTALLER_LIB"
mask_prompt_value "vhdazq6"
printf '\\n'
mask_prompt_value "PKV"
printf '\\n'
printf '\\n' | prompt_masked_value "Username" "vhdazq6"
"""

    result = subprocess.run(
        ["bash", "-c", script],
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "INSTALLER_LIB": str(ROOT / "public" / "scripts" / "installer_lib.sh"),
        },
    )

    assert result.stdout == "vh*****\nPK*\nvhdazq6"
    assert "dazq6" not in result.stderr


def test_public_installer_applies_selected_adapter_to_persisted_runtime_state() -> None:
    setup = (ROOT / "public" / "setup_and_run.sh").read_text(encoding="utf-8")

    assert "Existing Redis active selection will be preserved." not in setup
    assert "redis-cli --raw GET broker_runner:active_adapter_id" in setup
    assert "redis-cli SET broker_runner:active_adapter_id" in setup
    assert '"$INITIAL_ADAPTER" >/dev/null' in setup
    assert 'if [ "$ACTIVE_ADAPTER_SELECTION_CAPTURED" = "1" ]; then' in setup


def test_installer_env_writer_quotes_and_round_trips_special_characters(
    tmp_path: Path,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("UNCHANGED=value\nSPECIAL=old\n", encoding="utf-8")
    value = 'ib$user&name "quoted" C:\\trade\\path #tag'
    script = """
source "$INSTALLER_LIB"
env_set_quoted "$ENV_FILE" SPECIAL "$SPECIAL_VALUE"
read_env_value "$ENV_FILE" SPECIAL
"""

    result = subprocess.run(
        ["bash", "-c", script],
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "INSTALLER_LIB": str(ROOT / "public" / "scripts" / "installer_lib.sh"),
            "ENV_FILE": str(env_file),
            "SPECIAL_VALUE": value,
        },
    )

    assert result.stdout == value
    assert env_file.read_text(encoding="utf-8") == (
        "UNCHANGED=value\n"
        'SPECIAL="ib$$user&name \\"quoted\\" C:\\\\trade\\\\path #tag"\n'
    )


def test_installer_preserves_admin_username_with_spaces_around_assignment(
    tmp_path: Path,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        'ADMIN_USERNAME = "local$$operator"\nUNCHANGED=value\n',
        encoding="utf-8",
    )
    script = """
source "$INSTALLER_LIB"
CURRENT_ADMIN_USERNAME="$(read_env_value "$ENV_FILE" ADMIN_USERNAME)"
env_set_quoted "$ENV_FILE" ADMIN_USERNAME "$CURRENT_ADMIN_USERNAME"
printf '%s' "$CURRENT_ADMIN_USERNAME"
"""

    result = subprocess.run(
        ["bash", "-c", script],
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "INSTALLER_LIB": str(ROOT / "public" / "scripts" / "installer_lib.sh"),
            "ENV_FILE": str(env_file),
        },
    )

    assert result.stdout == "local$operator"
    assert env_file.read_text(encoding="utf-8") == (
        "UNCHANGED=value\n"
        'ADMIN_USERNAME="local$$operator"\n'
    )


def test_installer_keeps_typed_runtime_settings_unquoted(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        'BROKER_RUNNER_PROFILE_REGISTRY_ENABLED="false"\n',
        encoding="utf-8",
    )
    script = """
source "$INSTALLER_LIB"
env_set "$ENV_FILE" BROKER_RUNNER_PROFILE_REGISTRY_ENABLED true
"""

    subprocess.run(
        ["bash", "-c", script],
        check=True,
        env={
            **os.environ,
            "INSTALLER_LIB": str(ROOT / "public" / "scripts" / "installer_lib.sh"),
            "ENV_FILE": str(env_file),
        },
    )

    assert env_file.read_text(encoding="utf-8") == (
        "BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=true\n"
    )


def test_official_broker_runner_image_only_copies_the_sim_adapter() -> None:
    build_script = (ROOT / "scripts" / "deploy" / "build_and_push_public_images.sh").read_text(
        encoding="utf-8"
    )
    dockerfile = (ROOT / "docker" / "Dockerfile.broker_runner").read_text(encoding="utf-8")

    assert 'broker-runner-service|docker/Dockerfile.broker_runner' in build_script
    assert "public-multi-adapter" not in build_script
    assert "public-multi-adapter" not in dockerfile
    assert "COPY src/broker_adapters/sim ./src/broker_adapters/sim" in dockerfile
    assert "COPY src/broker_adapters ./src/broker_adapters" not in dockerfile


def test_selected_adapters_are_installed_as_persistent_plugins() -> None:
    setup = (ROOT / "public" / "setup_and_run.sh").read_text(encoding="utf-8")
    compose = (ROOT / "public" / "docker-compose.yml").read_text(encoding="utf-8")

    assert "Installing selected Adapter plugin: ibkr_paper" in setup
    assert "Installing selected Adapter plugin: alpaca_paper" in setup
    assert "activate_prepared_plugins" in setup
    assert "run_as_root()" in setup
    assert "BROKER_RUNNER_IBKR_PAPER_PROVIDER \"$(contains_profile" in setup
    assert "BROKER_RUNNER_PLUGIN_PATH" in compose
    assert "PYTHONPATH:" in compose
    assert "entries[p].load()" in setup
    assert 'PREPARED_PLUGIN_DIR="$(mktemp -d "${ROOT_DIR}/.broker-plugins.candidate.XXXXXX")"' in setup
    assert 'run_as_root mv "$PREPARED_PLUGIN_DIR" "$plugin_dir"' in setup
    assert 'run_as_root mv "$PLUGIN_BACKUP_DIR" "${ROOT_DIR}/data/broker-plugins"' in setup


def test_public_runner_receives_okx_profile_settings_from_the_root_env() -> None:
    compose = (ROOT / "public" / "docker-compose.yml").read_text(encoding="utf-8")

    assert "BROKER_RUNNER_CCXT_CRYPTO_EXCHANGE_ID:" in compose
    assert "BROKER_RUNNER_CCXT_CRYPTO_API_KEY:" in compose
    assert "BROKER_RUNNER_CCXT_CRYPTO_REQUEST_TIMEOUT_MS:" in compose
    assert "BROKER_RUNNER_CCXT_CRYPTO_PERPETUAL_ALLOWED_SYMBOLS:" in compose
    assert "BROKER_RUNNER_CCXT_CRYPTO_PERPETUAL_EXECUTION_TARGET_ID:" in compose
    assert "BROKER_RUNNER_CCXT_CRYPTO_PERPETUAL_MARKET_DATA_TARGET_ID:" in compose
    assert "BROKER_RUNNER_CCXT_CRYPTO_PERPETUAL_POSITION_MODE:" in compose
    assert "BROKER_RUNNER_CCXT_CRYPTO_PERPETUAL_MARGIN_MODE:" in compose
    assert "BROKER_RUNNER_CCXT_CRYPTO_PERPETUAL_FIXED_LEVERAGE:" in compose
    assert "BROKER_RUNNER_CCXT_CRYPTO_PUBLIC_DATA_ENABLED:" not in compose
    assert "BROKER_RUNNER_CCXT_CRYPTO_PRIVATE_READ_ENABLED:" not in compose
    assert "BROKER_RUNNER_CCXT_CRYPTO_TRADING_ENABLED:" not in compose
    assert "BROKER_RUNNER_CCXT_CRYPTO_MARKET_ORDER_ENABLED:" not in compose


def test_all_public_application_images_are_published_by_the_ghcr_release() -> None:
    compose = (ROOT / "public" / "docker-compose.yml").read_text(encoding="utf-8")
    build_script = (ROOT / "scripts" / "deploy" / "build_and_push_public_images.sh").read_text(
        encoding="utf-8"
    )
    prune_script = (ROOT / "scripts" / "deploy" / "prune_public_image_versions.sh").read_text(
        encoding="utf-8"
    )
    expected_images = {
        "backend",
        "broker-runner-service",
        "account-service",
        "orders-service",
        "market-data-service",
        "risk-service",
        "sim-service",
        "strategy-spec-service",
        "strategy-service",
        "screeners-service",
        "frontend",
    }

    assert "\n    build:" not in compose
    for image in expected_images:
        assert f"ghcr.io/winglight/algo-trader/{image}:" in compose
        assert f'"{image}|' in build_script
        assert f'"{image}"' in prune_script

    assert "--keep-untagged" in build_script
    assert "KEEP_UNTAGGED=1" in prune_script


def test_public_compose_uses_a_stable_project_name() -> None:
    compose = (ROOT / "public" / "docker-compose.yml").read_text(encoding="utf-8")

    assert compose.startswith("name: ${COMPOSE_PROJECT_NAME:-ati-local-runtime}\n")


def test_public_installer_migrates_legacy_shared_network_ownership_once() -> None:
    setup = (ROOT / "public" / "setup_and_run.sh").read_text(encoding="utf-8")

    assert "migrate_legacy_compose_owned_shared_network()" in setup
    assert ".shared-network-external-v1" in setup
    assert 'legacy_owner" = "middle"' in setup
    assert 'docker rm -f "$container_id"' in setup
    assert '-p "$legacy_owner"' in setup

    middle_compose = (ROOT / "public" / "middle" / "docker-compose.yml").read_text(
        encoding="utf-8"
    )
    assert middle_compose.startswith(
        "name: ${ATI_MIDDLE_COMPOSE_PROJECT_NAME:-ati-local-middle}\n"
    )
    assert "name: ${ATI_MARIADB_VOLUME_NAME:-middle_mariadb-data}" in middle_compose


def test_public_image_build_does_not_mutate_the_public_repository() -> None:
    build_script = (ROOT / "scripts" / "deploy" / "build_and_push_public_images.sh").read_text(
        encoding="utf-8"
    )

    assert "update_public_files.sh" not in "\n".join(
        line for line in build_script.splitlines() if not line.lstrip().startswith("#")
    )


def test_public_infrastructure_images_have_an_explicit_third_party_allowlist() -> None:
    compose = (ROOT / "public" / "middle" / "docker-compose.yml").read_text(encoding="utf-8")

    image_lines = {
        line.strip().removeprefix("image: ")
        for line in compose.splitlines()
        if line.strip().startswith("image: ")
    }
    assert image_lines == {
        "redis:7-alpine",
        "mariadb:11.4",
        "${ATI_IB_GATEWAY_IMAGE:-ghcr.io/gnzsnz/ib-gateway:10.42.1a}",
    }
