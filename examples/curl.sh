#!/usr/bin/env bash
# Petros Token Pools — cURL examples.
# Environment: PETROS_BASE_URL (default http://127.0.0.1:8080), PETROS_API_KEY.
set -euo pipefail

BASE="${PETROS_BASE_URL:-http://127.0.0.1:8080}"
KEY="${PETROS_API_KEY:?set PETROS_API_KEY to your Petros API key}"

echo "== models =="
curl -fsS "$BASE/v1/models" -H "Authorization: Bearer $KEY"

echo
echo "== non-streaming chat =="
curl -fsS "$BASE/v1/chat/completions" \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"petros-auto","messages":[{"role":"user","content":"Hello Petros"}],"max_tokens":128}'

echo
echo "== streaming chat (SSE) =="
curl -N -s "$BASE/v1/chat/completions" \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"petros-auto","stream":true,"messages":[{"role":"system","content":"Be brief."},{"role":"user","content":"Hello Petros"}],"max_tokens":128}'
