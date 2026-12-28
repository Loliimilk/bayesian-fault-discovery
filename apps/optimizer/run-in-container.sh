#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
if (( $# == 0 )); then
  set -- --replay-client-bo examples/search.json
fi
case "$1" in
  --replay-client-bo|--client-space|--plan-client-random|--plan-client-grid) ;;
  *) echo "Use --client-space, --plan-client-random, --plan-client-grid or --replay-client-bo." >&2; exit 2 ;;
esac
image=$(docker build --quiet --platform linux/amd64 -f apps/optimizer/Dockerfile .)
exec docker run --rm --pull=never --platform linux/amd64 --network=none --read-only \
  --user 65532:65532 --cap-drop=ALL --security-opt=no-new-privileges \
  --memory=512m --cpus=1 "$image" "$@"
