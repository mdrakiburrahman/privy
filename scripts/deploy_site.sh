#!/usr/bin/env bash
#
# Publish dist/site to the Azure Storage static website ($web), then check that the public endpoint
# serves this build. HTML, version.json, the manifest, and the icons are served with no-cache so a
# new build shows at once; the content-hashed script and stylesheet are cached for a year. Assets go
# first and index.html last, so the page never names files that are not there yet; blobs that are no
# longer part of the site are removed afterwards.
#
# Needs PRIVY_STATIC_SITE_STORAGE_NAME and PRIVY_STATIC_SITE_STORAGE_KEY (from BASE64_ENV or .env).
# PRIVY_STATIC_SITE_URL overrides the public endpoint that is checked.
#
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
source scripts/lib/environment.sh
trap cleanup_project_environment EXIT

SITE_DIR="${PRIVY_SITE_DIR:-dist/site}"
if [[ ! -f "$SITE_DIR/index.html" || ! -f "$SITE_DIR/version.json" ]]; then
  echo "No site in $SITE_DIR; run ./scripts/build_site.sh first." >&2
  exit 1
fi

load_project_environment "Deploying the Screen Control site"
require_environment_values PRIVY_STATIC_SITE_STORAGE_NAME PRIVY_STATIC_SITE_STORAGE_KEY
validate_optional_environment_values PRIVY_STATIC_SITE_URL
mask_environment_values PRIVY_STATIC_SITE_STORAGE_KEY
SITE_URL="${PRIVY_STATIC_SITE_URL:-https://privyhub.z9.web.core.windows.net/}"
SITE_URL="${SITE_URL%/}"

# The Azure CLI reads the account and key from the environment, so the key never appears in a
# process listing.
export AZURE_STORAGE_ACCOUNT="$PRIVY_STATIC_SITE_STORAGE_NAME"
export AZURE_STORAGE_KEY="$PRIVY_STATIC_SITE_STORAGE_KEY"
unset PRIVY_STATIC_SITE_STORAGE_KEY STORAGE_KEY PRIVY_RELAY_TOKEN PRIVY_RELAY_KEY PRIVY_RELAY_SEND_KEY PRIVY_RELAY_LISTEN_KEY
CONTAINER='$web'

content_type() {
  case "$1" in
    *.html) echo "text/html; charset=utf-8" ;;
    *.js) echo "text/javascript; charset=utf-8" ;;
    *.css) echo "text/css; charset=utf-8" ;;
    *.svg) echo "image/svg+xml" ;;
    *.png) echo "image/png" ;;
    *.webmanifest) echo "application/manifest+json" ;;
    *.json) echo "application/json" ;;
    *.txt) echo "text/plain; charset=utf-8" ;;
    *) echo "application/octet-stream" ;;
  esac
}

cache_control() {
  case "$1" in
    assets/*) echo "public, max-age=31536000, immutable" ;;
    *) echo "no-cache" ;;
  esac
}

upload() {
  local name="$1"
  echo ">> uploading $name"
  az storage blob upload \
    --container-name "$CONTAINER" \
    --name "$name" \
    --file "$SITE_DIR/$name" \
    --content-type "$(content_type "$name")" \
    --content-cache-control "$(cache_control "$name")" \
    --overwrite \
    --only-show-errors \
    --output none
}

mapfile -t FILES < <(cd "$SITE_DIR" && find . -type f -printf '%P\n' | LC_ALL=C sort)
for name in "${FILES[@]}"; do
  if [[ "$name" == assets/* ]]; then
    upload "$name"
  fi
done
for name in "${FILES[@]}"; do
  if [[ "$name" != assets/* && "$name" != *.html ]]; then
    upload "$name"
  fi
done
for name in "${FILES[@]}"; do
  if [[ "$name" == *.html && "$name" != index.html ]]; then
    upload "$name"
  fi
done
upload index.html

mapfile -t PUBLISHED < <(az storage blob list --container-name "$CONTAINER" --query '[].name' --output tsv --only-show-errors)
for name in "${PUBLISHED[@]}"; do
  if ! printf '%s\n' "${FILES[@]}" | grep -Fxq -- "$name"; then
    echo ">> removing $name"
    az storage blob delete --container-name "$CONTAINER" --name "$name" --only-show-errors --output none
  fi
done

COMMIT="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["commit"])' "$SITE_DIR/version.json")"
for attempt in $(seq 1 20); do
  served="$(curl -fsS --max-time 15 "$SITE_URL/version.json?check=$attempt" 2>/dev/null |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["commit"])' 2>/dev/null || true)"
  page="$(curl -fsS --max-time 15 "$SITE_URL/?check=$attempt" 2>/dev/null || true)"
  if [[ "$served" == "$COMMIT" && "$page" == *"<meta name=\"privy-build\" content=\"$COMMIT\">"* ]]; then
    echo ">> $SITE_URL serves build $COMMIT"
    exit 0
  fi
  sleep 3
done
environment_error "$SITE_URL does not serve build $COMMIT after deploying it."
exit 1
