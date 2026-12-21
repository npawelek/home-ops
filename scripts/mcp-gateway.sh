#!/usr/bin/env sh
set -eu
AGW_AUTH="Bearer $(security find-generic-password -s inference-gateway -a claude-code -w)"
export AGW_AUTH
# shellcheck disable=SC2016
exec mcp-remote "https://inference-gateway.${SECRET_DOMAIN}/mcp/$1" --header 'Authorization:${AGW_AUTH}'
