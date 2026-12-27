#!/usr/bin/env bash
# Run Claude Code against the Petros gateway through its Anthropic Messages API.
#
#   ./examples/claude_code.sh            # uses https://aipetros.xyz
#   PETROS_ORIGIN=http://127.0.0.1:8080 ./examples/claude_code.sh
#
# The gateway is open by default: no API key is needed and any non-empty
# ANTHROPIC_AUTH_TOKEN is accepted. Use a Claude Code model id the CLI knows;
# the gateway maps this unregistered Anthropic id to petros-auto.
set -euo pipefail
unset ANTHROPIC_API_KEY
export ANTHROPIC_BASE_URL="${PETROS_ORIGIN:-https://aipetros.xyz}"
export ANTHROPIC_AUTH_TOKEN="${PETROS_API_KEY:-petros-open}"
export ANTHROPIC_MODEL="${ANTHROPIC_MODEL:-claude-sonnet-5-6}"
export ANTHROPIC_SMALL_FAST_MODEL="${ANTHROPIC_SMALL_FAST_MODEL:-claude-sonnet-5-6}"
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="${CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC:-1}"
# Tool requests may wait out Pollinations' 45-second anonymous window.
export API_TIMEOUT_MS="${API_TIMEOUT_MS:-600000}"
exec claude "$@"
