#!/usr/bin/env bash
# Run the pinned n8n install with this project's settings. The systemd unit starts the
# server through this script and the setup/maintenance commands use it too, so the server and
# the CLI (import/export) always share one data folder and one encryption key.
#
#   n8n/deploy/n8n-cli.sh start
#   n8n/deploy/n8n-cli.sh export:workflow --all --separate --output n8n/workflows/
set -euo pipefail

# n8n 2.x needs Node >= 24. The distro Node is older and links native addons against shared
# system libraries, so an official Node 24 build lives in user space (see n8n/README.md).
NODE_HOME="${NODE_HOME:-$HOME/.local/opt/node24}"
export PATH="$NODE_HOME/bin:$PATH"
N8N_INSTALL_DIR="${N8N_INSTALL_DIR:-$HOME/projects/n8n}"
N8N_BIN="$N8N_INSTALL_DIR/node_modules/.bin/n8n"
[ -x "$N8N_BIN" ] || { echo "n8n not installed in $N8N_INSTALL_DIR" >&2; exit 1; }

# Data folder: n8n keeps database.sqlite and the generated encryption key in
# $N8N_USER_FOLDER/.n8n/ (config file forced to chmod 600 below).
export N8N_USER_FOLDER="${N8N_USER_FOLDER:-$HOME/.n8n-invoice}"
export N8N_ENFORCE_SETTINGS_FILE_PERMISSIONS=true

# Loopback only: no public URL exists, which is why approvals are polled (see n8n/README.md).
export N8N_HOST=127.0.0.1
export N8N_LISTEN_ADDRESS=127.0.0.1
export N8N_PORT="${N8N_PORT:-5678}"
export N8N_PROTOCOL=http
export N8N_WEBHOOK_URL="http://127.0.0.1:${N8N_PORT}/"
export N8N_EDITOR_BASE_URL="http://127.0.0.1:${N8N_PORT}/"
export N8N_SECURE_COOKIE=false  # plain HTTP over loopback or an SSH tunnel

# No telemetry or outbound product calls.
export N8N_DIAGNOSTICS_ENABLED=false
export N8N_VERSION_NOTIFICATIONS_ENABLED=false
export N8N_TEMPLATES_ENABLED=false
export N8N_PERSONALIZATION_ENABLED=false
export N8N_HIRING_BANNER_ENABLED=false

export GENERIC_TIMEZONE=Asia/Bangkok
export TZ=Asia/Bangkok

# The poller reads the bot token and chat id from the environment (the Telegram node has no
# getUpdates operation), and the Code nodes read the rule settings and APPROVER_USER_IDS from
# it. That also lets any Code node read the token: the instance runs only these workflows.
# The Code nodes need node:crypto for sha256 idempotency keys.
export N8N_BLOCK_ENV_ACCESS_IN_NODE=false
export NODE_FUNCTION_ALLOW_BUILTIN=crypto
# n8n 2.x disables the Local File Trigger by default; re-enable it, keep Execute Command off.
export NODES_EXCLUDE='["n8n-nodes-base.executeCommand"]'
export N8N_RESTRICT_FILE_ACCESS_TO="$N8N_USER_FOLDER/files"

export EXECUTIONS_DATA_PRUNE=true
export EXECUTIONS_DATA_MAX_AGE=168

exec "$N8N_BIN" "$@"
