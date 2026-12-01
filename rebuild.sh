#!/usr/bin/env bash
set -euo pipefail

docker compose build flask huey
docker compose up -d --no-deps flask huey
docker exec nginx nginx -s reload
