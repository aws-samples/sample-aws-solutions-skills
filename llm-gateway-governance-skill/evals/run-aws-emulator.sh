#!/bin/sh
# Usage: sh evals/run-aws-emulator.sh <local-gateway-image> [local-emulator-image]
set -eu
gateway=${1:?Pass the local LiteLLM gateway image tag}
emulator=${2:-llmgw-aws-emulator:1.0.569}
root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)

# Both processes share only loopback. No host port, AWS profile, or Docker socket.
id=$(docker run --pull=never --rm -d --network none --memory=2g --memory-swap=2g \
  --mount type=volume,destination=/home/emulator/.aws/emulator \
  "$emulator" -p 9297 --idle-timeout 180)
trap 'docker rm -fv "$id" >/dev/null 2>&1 || :' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
docker exec "$id" aws-emulator --version
docker run --pull=never --rm --network "container:$id" --volumes-from "$id:ro" \
  --mount "type=bind,src=$root/evals/aws-emulator-smoke.py,dst=/test/smoke.py,readonly" \
  --mount "type=bind,src=$root/shared/patterns/lambda-handlers.md,dst=/test/handlers.md,readonly" \
  --entrypoint /app/.venv/bin/python "$gateway" /test/smoke.py
