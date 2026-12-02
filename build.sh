#!/usr/bin/env bash
# (c) IMT - Information Management Technology AG, CH-9470 Buchs, www.imt.ch.

set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if [ "$#" -ne 0 ]; then
	echo "Usage: $0" >&2
	exit 1
fi

if [ ! -f .env ]; then
	echo "Missing required environment file: .env" >&2
	exit 1
fi

# The image tag comes from the selected compose file (open-webui:local or open-webui-stage:local).
BUILD_HASH="$(git rev-parse HEAD 2>/dev/null || echo dev-build)" \
	docker compose --env-file .env build
