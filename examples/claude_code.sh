#!/usr/bin/env bash
# Run Claude Code against the Petros gateway through its Anthropic Messages API.
#
#   ./examples/claude_code.sh            # uses https://aipetros.xyz
#   PETROS_ORIGIN=http://127.0.0.1:8080 ./examples/claude_code.sh
#
# The gateway is open by default: no API key is needed and any non-empty
# ANTHROPIC_AUTH_TOKEN is accepted. Claude model names the gateway does not
# know are routed to petros-auto, so the models below are optional.
set -euo pipefail
export ANTHROPIC_BASE_URL="${PETROS_ORIGIN:-https://aipetros.xyz}"
export ANTHROPIC_AUTH_TOKEN="${PETROS_API_KEY:-petros-open}"
export ANTHROPIC_MODEL="${ANTHROPIC_MODEL:-petros-auto}"
export ANTHROPIC_SMALL_FAST_MODEL="${ANTHROPIC_SMALL_FAST_MODEL:-petros-auto}"
exec claude "$@"
