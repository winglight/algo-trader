#!/usr/bin/env bash
# Docker images run Linux; select the architecture of this build host.
native_build_platform() {
  case "$(uname -m)" in
    x86_64|amd64) printf '%s\n' linux/amd64 ;;
    aarch64|arm64) printf '%s\n' linux/arm64 ;;
    *) echo "Unsupported native build architecture: $(uname -m)" >&2; return 1 ;;
  esac
}
