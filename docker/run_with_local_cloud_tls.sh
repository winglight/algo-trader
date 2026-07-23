#!/bin/sh
set -eu

# The source-mounted local compose stack resolves the production cloud names
# to its local Caddy edge. Caddy intentionally uses the same Cloudflare Origin
# certificate as the VPS, so local Python clients must add the public Origin CA
# root without replacing their normal public CA trust bundle.
cloudflare_origin_root="/app/cloud/certs/cloudflare-origin-rsa-root.pem"
local_ca_bundle="/tmp/ati-local-cloud-ca-bundle.pem"

if [ ! -s "$cloudflare_origin_root" ]; then
  echo "Missing Cloudflare Origin CA root: $cloudflare_origin_root" >&2
  exit 1
fi

default_ca_bundle="$(
  python3 -c 'import certifi; print(certifi.where())' 2>/dev/null \
    || printf '%s\n' /etc/ssl/certs/ca-certificates.crt
)"
if [ ! -s "$default_ca_bundle" ]; then
  echo "Missing default CA bundle: $default_ca_bundle" >&2
  exit 1
fi

{
  cat "$default_ca_bundle"
  printf '\n'
  cat "$cloudflare_origin_root"
} > "$local_ca_bundle"
chmod 0644 "$local_ca_bundle"

export SSL_CERT_FILE="$local_ca_bundle"
export REQUESTS_CA_BUNDLE="$local_ca_bundle"
export CURL_CA_BUNDLE="$local_ca_bundle"

exec "$@"
