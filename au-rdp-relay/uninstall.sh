#!/usr/bin/env bash
set -euo pipefail

readonly UNIT_NAME="au-rdp-relay.service"

die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

note() {
    printf '%s\n' "$*"
}

usage() {
    cat <<'EOF'
Usage: uninstall.sh [--user|--system]

  --user    Remove the systemd user service (default).
  --system  Remove the system service; run with sudo.
EOF
}

mode="user"
case "${1:-}" in
    ""|--user) mode="user" ;;
    --system) mode="system" ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown argument: $1" ;;
esac
if (( $# > 1 )); then
    usage >&2
    die "too many arguments"
fi

if [[ "$mode" == "system" ]]; then
    [[ "${EUID:-$(id -u)}" -eq 0 ]] || die "run with sudo for --system: sudo $0 --system"
    unit_dir="/etc/systemd/system"
    systemctl_cmd=(systemctl)
else
    [[ "${EUID:-$(id -u)}" -ne 0 ]] || die "run without sudo for a user service; use --system for a system service"
    unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    systemctl_cmd=(systemctl --user)
fi

unit_path="$unit_dir/$UNIT_NAME"
dropin_dir="$unit_dir/$UNIT_NAME.d"
dropin_path="$dropin_dir/10-run-as-user.conf"

if [[ ! -e "$unit_path" && ! -e "$dropin_path" ]]; then
    note "not installed: $unit_path"
    exit 0
fi

if "${systemctl_cmd[@]}" is-active --quiet "$UNIT_NAME"; then
    "${systemctl_cmd[@]}" stop "$UNIT_NAME"
fi
"${systemctl_cmd[@]}" disable "$UNIT_NAME" >/dev/null 2>&1 || true

if [[ -e "$unit_path" ]]; then
    rm -- "$unit_path"
fi
if [[ -e "$dropin_path" ]]; then
    rm -- "$dropin_path"
fi
if [[ -d "$dropin_dir" ]]; then
    rmdir -- "$dropin_dir" 2>/dev/null || true
fi

"${systemctl_cmd[@]}" daemon-reload
"${systemctl_cmd[@]}" reset-failed "$UNIT_NAME" >/dev/null 2>&1 || true
note "removed $UNIT_NAME"
