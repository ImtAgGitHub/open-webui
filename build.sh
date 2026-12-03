#!/usr/bin/env bash
# (c) IMT - Information Management Technology AG, CH-9470 Buchs, www.imt.ch.

# Builds the image imt-open-webui:<tag> from the current checkout. Deployment (Compose, .env, data)
# is configured in IMT_AI_Frontend (open-webui/), which pins the tag to run.

set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if [ "$#" -ne 1 ] || [ -z "$1" ]; then
	echo "Usage: $0 <tag>   (e.g. $0 v0.12.5; use the tag pinned in IMT_AI_Frontend/open-webui/docker-compose.yaml)" >&2
	exit 1
fi

docker build --build-arg BUILD_HASH="$(git rev-parse HEAD)" -t "imt-open-webui:$1" .
