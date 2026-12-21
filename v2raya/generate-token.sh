#!/usr/bin/env bash
set -euo pipefail

printf 'v2rayA username: '; read -r V2RAYA_USER
printf 'v2rayA password: '; read -r -s V2RAYA_PASS; printf '\n'

jq -n --arg u "$V2RAYA_USER" --arg p "$V2RAYA_PASS" \
  '{username:$u,password:$p}' \
  | curl -sS -X POST http://127.0.0.1:2017/api/login \
      -H 'Content-Type: application/json' \
      --data-binary @- \
  | jq -er 'if .code=="SUCCESS" then .data.token else error(.message // "login failed") end'

unset V2RAYA_USER V2RAYA_PASS
