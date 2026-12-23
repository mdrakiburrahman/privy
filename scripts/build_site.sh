#!/usr/bin/env bash
#
# Build the static Screen Control site into dist/site, stamped with the commit it was built from.
#
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

COMMIT="${PRIVY_SITE_COMMIT:-${GITHUB_SHA:-$(git rev-parse HEAD)}}"
uv run --locked python -m privy.hub.screen_site dist/site --commit "$COMMIT" >/dev/null
echo ">> built dist/site for commit $COMMIT"
