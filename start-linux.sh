#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
umask 077
if [[ ! -x .venv/bin/python ]]; then
  printf '运行环境尚未安装，请先运行 bash install-linux.sh。\n' >&2
  exit 1
fi
# `--local` is for a workstation with its own browser. Cloud startup requires
# both the SSH tunnel and a separate application password.
if [[ ${1:-} == --local ]]; then
  shift
  if [[ -n ${SSH_CONNECTION:-} ]]; then
    printf 'SSH 会话中请使用默认远程登录模式。\n' >&2
    exit 1
  fi
  exec .venv/bin/python -X utf8 scripts/server.py "$@"
fi
if [[ -z ${VOICE_STUDIO_PASSWORD:-} ]]; then
  read -rsp '设置工作台密码（至少 16 个字符）：' VOICE_STUDIO_PASSWORD
  printf '\n'
  export VOICE_STUDIO_PASSWORD
fi
exec .venv/bin/python -X utf8 scripts/server.py --remote "$@"
