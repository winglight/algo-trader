#!/usr/bin/env bash
# Sourced by deploy_update_cloud.sh; all lifecycle operations target Options only.

options_public_peer_compose() {
  local container="$1" public_dir="$2" files project file
  local -a config_files=()
  files="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$container")"
  project="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$container")"
  [[ "$project" == ati-local-runtime && -n "$files" ]] || die "Unexpected public Compose identity: $container"
  IFS=, read -r -a config_files <<<"$files"
  OPTIONS_PEER_COMPOSE=(docker compose --project-directory "$public_dir" -p "$project")
  for file in "${config_files[@]}"; do
    [[ "$file" == /* && -f "$file" ]] || die "Public Compose input unavailable: $file"
    OPTIONS_PEER_COMPOSE+=(-f "$file")
  done
}

deploy_options_vps() {
  export OPTIONS_RUNTIME_DIR="${OPTIONS_RUNTIME_DIR:-$HOME/ati-options-runtime}"
  export OPTIONS_PUBLIC_NETWORK="${OPTIONS_PUBLIC_NETWORK:-stack}"
  export OPTIONS_PUBLIC_RUNTIME_DIR="${OPTIONS_PUBLIC_RUNTIME_DIR:-$HOME/ati-local-runtime}"
  local public_dir="$OPTIONS_PUBLIC_RUNTIME_DIR"
  local helper="$ROOT_DIR/scripts/deploy/options_vps.py"
  local compose_file="$ROOT_DIR/docker/docker-compose.options-vps.yml"
  local state="$OPTIONS_RUNTIME_DIR/source-fingerprint" before after base_id
  local -a compose=(docker compose -p ati-options-runtime -f "$compose_file")
  local -a maintenance enable=()
  [[ -f "$public_dir/docker-compose.yml" ]] || die "Public runtime Compose is missing"
  base_id="$(docker inspect --format '{{.Image}}' algo-trader-backend)"
  export OPTIONS_BASE_IMAGE="ati-options-public-base:${base_id#sha256:}"
  maintenance=(docker run --rm --network "$OPTIONS_PUBLIC_NETWORK" --user "$(id -u):$(id -g)" --entrypoint python3
    -v "$public_dir:/public" -v "$OPTIONS_RUNTIME_DIR:/options-runtime"
    -v "$helper:/deploy/options_vps.py:ro" "$base_id" /deploy/options_vps.py)
  [[ "${ENABLE_OPTIONS_PEERS:-0}" -eq 0 ]] || enable=(--enable)
  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "Options: prepare independent env, fingerprint source/SDK/auth/base, build changed images, apply Options schema and verify routing."
    log "Options peer initialization requested: ${ENABLE_OPTIONS_PEERS:-0}; existing public image versions are retained."
    run env BUILDX_BUILDER=default "${compose[@]}" build options-service frontend-options
    run "${compose[@]}" up -d --no-deps --no-build --pull never --wait --wait-timeout 120 options-service frontend-options
    return
  fi
  # Snapshot every public container before any configuration/lifecycle changes.
  mkdir -p "$OPTIONS_RUNTIME_DIR"
  chmod 700 "$OPTIONS_RUNTIME_DIR"
  python3 "$helper" snapshot --runtime "$OPTIONS_RUNTIME_DIR"
  docker network inspect "$OPTIONS_PUBLIC_NETWORK" >/dev/null
  if [[ "${ENABLE_OPTIONS_PEERS:-0}" -eq 1 ]]; then
    "${maintenance[@]}" idle
  fi
  run "${maintenance[@]}" configure "${enable[@]}"
  after="$(python3 "$helper" fingerprint --root "$ROOT_DIR" --sdk "$SDK_DIR" --runtime "$OPTIONS_RUNTIME_DIR" --base "$base_id")"
  before="$([[ ! -f "$state" ]] || cat "$state")"
  if [[ "$before" != "$after" || "$FORCE_DEPLOY" -eq 1 ]]; then
    run docker image tag "$base_id" "$OPTIONS_BASE_IMAGE"
    # Sequential builds bound peak memory on the shared VPS.
    # A docker-container builder cannot resolve daemon-local public base tags.
    run env BUILDX_BUILDER=default "${compose[@]}" build options-service
    run env BUILDX_BUILDER=default "${compose[@]}" build frontend-options
    run "${compose[@]}" run --rm --no-deps --pull never --entrypoint python3 options-service /deploy/options_vps.py schema
  fi
  if [[ "${ENABLE_OPTIONS_PEERS:-0}" -eq 1 ]]; then
    local peer name image_id wanted port
    # config --images includes dependency images; select the service explicitly.
    # Check every peer before starting any lifecycle operation.
    for peer in broker-runner-service account-service market-data-service orders-service risk-service; do
      case "$peer" in
        broker-runner-service) name=broker-runner ;;
        market-data-service) name=market-data ;;
        *) name="${peer%-service}" ;;
      esac
      image_id="$(docker inspect --format '{{.Image}}' "algo-trader-$name")"
      options_public_peer_compose "algo-trader-$name" "$public_dir"
      wanted="$("${OPTIONS_PEER_COMPOSE[@]}" config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"][sys.argv[1]]["image"])' "$peer")"
      [[ "$(docker image inspect --format '{{.Id}}' "$wanted")" == "$image_id" ]] || die "Public image drift for $peer; refusing replacement"
    done
    "${maintenance[@]}" idle
    for peer in broker-runner-service account-service market-data-service orders-service risk-service; do
      case "$peer" in
        broker-runner-service) name=broker-runner; port=8115 ;;
        market-data-service) name=market-data; port=8102 ;;
        account-service) name=account; port=8100 ;;
        orders-service) name=orders; port=8101 ;;
        risk-service) name=risk; port=8103 ;;
      esac
      options_public_peer_compose "algo-trader-$name" "$public_dir"
      run "${OPTIONS_PEER_COMPOSE[@]}" up -d --no-deps --no-build --pull never --force-recreate "$peer"
      verify_narrow_backend "algo-trader-$name" "$port"
    done
  fi
  run "${compose[@]}" up -d --no-deps --no-build --pull never --wait --wait-timeout 120 options-service frontend-options
  python3 "$helper" health
  "${maintenance[@]}" peers
  python3 "$helper" unchanged --runtime "$OPTIONS_RUNTIME_DIR" "${enable[@]}"
  printf '%s\n' "$after" >"$state.tmp"
  mv "$state.tmp" "$state"
  log "Options deployment verified; public images retained. Future ./deploy_update.sh runs include Options updates."
}

