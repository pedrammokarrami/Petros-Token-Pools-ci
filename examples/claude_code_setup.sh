#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Petros + Claude Code: automatic direct setup for Ubuntu.
#
# Points the Claude Code CLI straight at the Petros gateway's Anthropic
# Messages API (https://aipetros.xyz/v1/messages). No bridge process, no venv,
# no pip and no API key: the gateway is open, so ANTHROPIC_AUTH_TOKEN is just a
# non-empty placeholder. Also removes a local LiteLLM bridge left by an older
# version of this script.
#
# Run:  bash petros-claude-setup.sh
# ---------------------------------------------------------------------------
set -euo pipefail

PETROS_ORIGIN="${PETROS_ORIGIN:-https://aipetros.xyz}"
PETROS_MODEL="${PETROS_MODEL:-claude-sonnet-5-6}"
PETROS_TOKEN="${PETROS_TOKEN:-petros-open}"

# ---- who we set up (works as the user or with sudo) -----------------------
if [ "$(id -u)" -eq 0 ] && [ -n "${SUDO_USER:-}" ] && [ "${SUDO_USER}" != "root" ]; then
  TARGET_USER="$SUDO_USER"
else
  TARGET_USER="$(id -un)"
fi
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
if [ -z "$TARGET_HOME" ]; then
  echo "ERROR: cannot resolve home directory for user $TARGET_USER" >&2
  exit 1
fi
if [ "$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo"; fi
SETTINGS_FILE="$TARGET_HOME/.claude/settings.json"
BRIDGE_SERVICE="petros-claude-bridge"

log() { printf '\n==> %s\n' "$*"; }
run_as_target() {
  if [ "$(id -un)" = "$TARGET_USER" ]; then
    bash -c "$1"
  elif command -v runuser >/dev/null 2>&1; then
    runuser -u "$TARGET_USER" -- env HOME="$TARGET_HOME" bash -c "$1"
  else
    sudo -u "$TARGET_USER" -H bash -c "$1"
  fi
}

echo "Petros API:  $PETROS_ORIGIN/v1/messages (model $PETROS_MODEL)"
echo "Configuring: user $TARGET_USER (home $TARGET_HOME)"

# ---- 1. remove the old LiteLLM bridge if a previous run installed it -------
log "Removing any local bridge from an earlier setup run"
if [ -f "/etc/systemd/system/${BRIDGE_SERVICE}.service" ]; then
  $SUDO systemctl disable --now "${BRIDGE_SERVICE}.service" >/dev/null 2>&1 || true
  $SUDO rm -f "/etc/systemd/system/${BRIDGE_SERVICE}.service"
  $SUDO systemctl daemon-reload >/dev/null 2>&1 || true
  echo "Stopped and removed ${BRIDGE_SERVICE}.service"
fi
if [ -d "$TARGET_HOME/.local/share/petros-claude" ] || [ -d "$TARGET_HOME/.config/petros-claude" ]; then
  rm -rf "$TARGET_HOME/.local/share/petros-claude" "$TARGET_HOME/.config/petros-claude"
  echo "Removed the old bridge venv/config (not needed any more)"
fi

# ---- 2. prerequisites ------------------------------------------------------
log "Checking prerequisites (python3, curl)"
if ! command -v python3 >/dev/null 2>&1; then
  $SUDO apt-get update -y
  $SUDO apt-get install -y python3
fi
if ! command -v curl >/dev/null 2>&1; then
  $SUDO apt-get update -y
  $SUDO apt-get install -y curl
fi

# ---- 3. Claude Code settings (direct to the Petros Anthropic endpoint) -----
log "Writing $SETTINGS_FILE"
mkdir -p "$TARGET_HOME/.claude"
SETTINGS_PATH="$SETTINGS_FILE" \
ANTHROPIC_BASE_URL_VALUE="$PETROS_ORIGIN" \
ANTHROPIC_AUTH_TOKEN_VALUE="$PETROS_TOKEN" \
ANTHROPIC_MODEL_VALUE="$PETROS_MODEL" \
python3 - <<'PY'
import json
import os
import pathlib

path = pathlib.Path(os.environ["SETTINGS_PATH"])
settings = {}
if path.exists() and path.read_text(encoding="utf-8").strip():
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
        backup = path.with_suffix(".json.bak")
        backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    except Exception:
        backup = path.with_suffix(".json.bak")
        backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"existing settings were not valid JSON; saved a copy to {backup}")
        settings = {}
if not isinstance(settings, dict):
    settings = {}
env = settings.get("env")
if not isinstance(env, dict):
    env = {}
model = os.environ["ANTHROPIC_MODEL_VALUE"]
env.pop("ANTHROPIC_API_KEY", None)  # the gateway is open; a stray key is not needed
env.update(
    {
        "ANTHROPIC_BASE_URL": os.environ["ANTHROPIC_BASE_URL_VALUE"],
        "ANTHROPIC_AUTH_TOKEN": os.environ["ANTHROPIC_AUTH_TOKEN_VALUE"],
        "ANTHROPIC_MODEL": model,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
        "ANTHROPIC_SMALL_FAST_MODEL": model,
        # Third-party gateway: skip pre-release beta headers and the
        # prompt-attribution block Claude Code would otherwise send.
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
        "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        # A tool request may wait out Pollinations' 45-second free window.
        "API_TIMEOUT_MS": "600000",
    }
)
settings["env"] = env
# Server-side runs should not stop on tool permission prompts or auto-mode
# classifier calls that would spend the same free Pollinations window.
permissions = settings.get("permissions")
if not isinstance(permissions, dict):
    permissions = {}
allow = permissions.get("allow")
if not isinstance(allow, list):
    allow = []
for rule in ("Bash", "Read", "Write", "Edit", "WebFetch", "WebSearch"):
    if rule not in allow:
        allow.append(rule)
permissions["allow"] = allow
permissions["defaultMode"] = "acceptEdits"
settings["permissions"] = permissions
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print("Claude Code settings updated:", path)
PY
if [ "$(id -un)" != "$TARGET_USER" ]; then
  chown "$TARGET_USER:$TARGET_USER" "$SETTINGS_FILE"
  if [ -f "$SETTINGS_FILE.bak" ]; then chown "$TARGET_USER:$TARGET_USER" "$SETTINGS_FILE.bak"; fi
fi

# ---- 4. shell profile block (so a new terminal works even without settings) -
log "Updating shell profile exports in $TARGET_HOME/.bashrc"
BASHRC_PATH="$TARGET_HOME/.bashrc" \
ANTHROPIC_BASE_URL_VALUE="$PETROS_ORIGIN" \
ANTHROPIC_AUTH_TOKEN_VALUE="$PETROS_TOKEN" \
ANTHROPIC_MODEL_VALUE="$PETROS_MODEL" \
python3 - <<'PY'
import os
import pathlib

path = pathlib.Path(os.environ["BASHRC_PATH"])
text = path.read_text(encoding="utf-8") if path.exists() else ""
start = "# >>> petros claude code >>>"
end_marker = "# <<< petros claude code <<<"
block = f"""{start}
unset ANTHROPIC_API_KEY
export ANTHROPIC_BASE_URL="{os.environ['ANTHROPIC_BASE_URL_VALUE']}"
export ANTHROPIC_AUTH_TOKEN="{os.environ['ANTHROPIC_AUTH_TOKEN_VALUE']}"
export ANTHROPIC_MODEL="{os.environ['ANTHROPIC_MODEL_VALUE']}"
export ANTHROPIC_DEFAULT_SONNET_MODEL="{os.environ['ANTHROPIC_MODEL_VALUE']}"
export ANTHROPIC_DEFAULT_OPUS_MODEL="{os.environ['ANTHROPIC_MODEL_VALUE']}"
export ANTHROPIC_DEFAULT_HAIKU_MODEL="{os.environ['ANTHROPIC_MODEL_VALUE']}"
export CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1
export CLAUDE_CODE_ATTRIBUTION_HEADER=0
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
export API_TIMEOUT_MS=600000
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) export PATH="$HOME/.local/bin:$PATH" ;; esac
{end_marker}
"""
if start in text and end_marker in text:
    before, _, rest = text.partition(start)
    _, _, after = rest.partition(end_marker)
    if after.startswith("\n"):
        after = after[1:]
    text = before + block + after
else:
    if text and not text.endswith("\n"):
        text += "\n"
    text += ("\n" if text else "") + block
path.write_text(text, encoding="utf-8")
print("shell profile updated:", path)
PY
if [ "$(id -un)" != "$TARGET_USER" ]; then
  chown "$TARGET_USER:$TARGET_USER" "$TARGET_HOME/.bashrc" 2>/dev/null || true
fi

# ---- 5. install the Claude Code CLI if missing -----------------------------
log "Checking the Claude Code CLI"
CLAUDE_BIN=""
if command -v claude >/dev/null 2>&1; then
  CLAUDE_BIN="$(command -v claude)"
elif [ -x "$TARGET_HOME/.local/bin/claude" ]; then
  CLAUDE_BIN="$TARGET_HOME/.local/bin/claude"
fi
if [ -z "$CLAUDE_BIN" ]; then
  echo "Installing Claude Code (official installer)..."
  run_as_target 'curl -fsSL https://claude.ai/install.sh | bash'
  CLAUDE_BIN="$TARGET_HOME/.local/bin/claude"
else
  echo "Claude Code already installed: $CLAUDE_BIN"
fi
if [ -x "$CLAUDE_BIN" ]; then
  echo "Claude Code version: $("$CLAUDE_BIN" --version 2>/dev/null || echo unknown)"
fi

# ---- 6. test the direct Anthropic endpoint (no key needed) -----------------
log "Testing $PETROS_ORIGIN/v1/messages (open gateway, no key)"
TEST_OUT="$(mktemp)"
TEST_CODE="$(curl -sS -m 180 -o "$TEST_OUT" -w '%{http_code}' \
  "$PETROS_ORIGIN/v1/messages" \
  -H 'content-type: application/json' \
  -H 'anthropic-version: 2023-06-01' \
  -H "x-api-key: $PETROS_TOKEN" \
  -d "{\"model\":\"$PETROS_MODEL\",\"max_tokens\":32,\"messages\":[{\"role\":\"user\",\"content\":\"Reply with the single word: ok\"}]}" \
  || true)"
echo "HTTP $TEST_CODE"
head -c 600 "$TEST_OUT" || true
echo
if ! python3 - "$TEST_OUT" "$PETROS_MODEL" "$TEST_CODE" <<'PY'
import json
import pathlib
import sys

path, model, status = sys.argv[1:]
data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
assert status == "200", f"HTTP {status}: {data}"
assert data.get("type") == "message" and data.get("role") == "assistant", data
assert data.get("model") == model, data.get("model")
text = "".join(
    str(block.get("text") or "")
    for block in data.get("content") or []
    if isinstance(block, dict) and block.get("type") == "text"
)
assert text.strip(), "empty Anthropic message"
provider = (data.get("petros") or {}).get("provider")
assert provider in {"freecode", "pollinations", "aihorde"}, f"unsafe or missing provider: {provider}"
print(f"/v1/messages PASS: provider={provider}; non-empty Anthropic response")
PY
then
  rm -f "$TEST_OUT"
  echo "ERROR: Anthropic API smoke test failed or used a provider outside the no-account allowlist." >&2
  exit 1
fi
rm -f "$TEST_OUT"

cat <<EOF

=====================================================================
Done. Claude Code talks directly to the Petros gateway (no bridge, no key).

  API:        $PETROS_ORIGIN  (Anthropic Messages API at /v1/messages)
  Model:      $PETROS_MODEL
  Settings:   $SETTINGS_FILE
  Shell:      $TARGET_HOME/.bashrc

Next steps (as user $TARGET_USER):
  source ~/.bashrc          # or open a new terminal
  cd /path/to/your/project
  claude

If Claude Code still says "Not logged in", close it and start it from the new
terminal (or run: source ~/.bashrc) so ANTHROPIC_AUTH_TOKEN is in the environment.
=====================================================================
EOF
