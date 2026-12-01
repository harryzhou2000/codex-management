#!/usr/bin/env bash
set -euo pipefail

readonly UNIT_NAME="au-rdp-relay.service"
readonly DEFAULT_LOCAL_PORT="13389"
readonly DEFAULT_REMOTE_PORT="3389"
readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly UNIT_TEMPLATE="$SCRIPT_DIR/$UNIT_NAME.in"

die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

note() {
    printf '%s\n' "$*"
}

usage() {
    cat <<'EOF'
Usage: install.sh [--user|--system]

  --user    Install a systemd user service (default).
  --system  Install a system service; run with sudo.

Environment:
  AU_RDP_LOCAL_PORT   Local loopback port (default 13389).
  AU_RDP_REMOTE_PORT  RDP port on au (default 3389).
  AU_RDP_USER         Account for --system (default: SUDO_USER).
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

local_port="${AU_RDP_LOCAL_PORT:-$DEFAULT_LOCAL_PORT}"
remote_port="${AU_RDP_REMOTE_PORT:-$DEFAULT_REMOTE_PORT}"

[[ "$local_port" =~ ^[0-9]+$ ]] || die "AU_RDP_LOCAL_PORT must be numeric"
[[ "$remote_port" =~ ^[0-9]+$ ]] || die "AU_RDP_REMOTE_PORT must be numeric"
(( local_port >= 1 && local_port <= 65535 )) || die "AU_RDP_LOCAL_PORT is out of range"
(( remote_port >= 1 && remote_port <= 65535 )) || die "AU_RDP_REMOTE_PORT is out of range"

[[ -r "$UNIT_TEMPLATE" ]] || die "missing unit template: $UNIT_TEMPLATE"
command -v ssh >/dev/null 2>&1 || die "ssh is not installed"
command -v systemctl >/dev/null 2>&1 || die "systemctl is not installed"
command -v getent >/dev/null 2>&1 || die "getent is not installed"
ssh_bin="$(command -v ssh)"

if [[ "$mode" == "system" ]]; then
    [[ "${EUID:-$(id -u)}" -eq 0 ]] || die "run with sudo for --system: sudo $0 --system"
    target_user="${AU_RDP_USER:-${SUDO_USER:-}}"
    [[ -n "$target_user" && "$target_user" != "root" ]] || die "set AU_RDP_USER to the account that owns the SSH key"
    id "$target_user" >/dev/null 2>&1 || die "user does not exist: $target_user"
    target_home="$(getent passwd "$target_user" | cut -d: -f6)"
    target_group="$(id -gn "$target_user")"
    [[ -n "$target_home" && -d "$target_home" ]] || die "cannot determine home directory for $target_user"
    command -v runuser >/dev/null 2>&1 || die "runuser is required for --system"
    unit_dir="/etc/systemd/system"
    systemctl_cmd=(systemctl)
    ssh_check_cmd=(runuser -u "$target_user" -- env "HOME=$target_home" "$ssh_bin" -o BatchMode=yes -o ConnectTimeout=8 au whoami)
else
    [[ "${EUID:-$(id -u)}" -ne 0 ]] || die "run without sudo for a user service; use --system for a system service"
    unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    systemctl_cmd=(systemctl --user)
    ssh_check_cmd=("$ssh_bin" -o BatchMode=yes -o ConnectTimeout=8 au whoami)
fi

if command -v ss >/dev/null 2>&1; then
    if ss -H -ltn "sport = :$local_port" | grep -q .; then
        if ! "${systemctl_cmd[@]}" is-active --quiet "$UNIT_NAME" 2>/dev/null; then
            die "local port $local_port is already in use; set AU_RDP_LOCAL_PORT to another port"
        fi
    fi
fi

note "Checking SSH access to au..."
if ! "${ssh_check_cmd[@]}" >/dev/null 2>&1; then
    die "ssh au did not work with key authentication; run 'ssh au' once to verify the host key and key"
fi

unit_path="$unit_dir/$UNIT_NAME"
install -d -m 0755 "$unit_dir"
tmp_unit="$(mktemp "$unit_dir/.$UNIT_NAME.XXXXXX")"
sed -e "s/@LOCAL_PORT@/$local_port/g" -e "s/@REMOTE_PORT@/$remote_port/g" "$UNIT_TEMPLATE" >"$tmp_unit"
chmod 0644 "$tmp_unit"
mv -- "$tmp_unit" "$unit_path"

if [[ "$mode" == "system" ]]; then
    dropin_dir="$unit_dir/$UNIT_NAME.d"
    dropin_path="$dropin_dir/10-run-as-user.conf"
    install -d -m 0755 "$dropin_dir"
    tmp_dropin="$(mktemp "$dropin_dir/.10-run-as-user.XXXXXX")"
    {
        printf '[Service]\n'
        printf 'User=%s\n' "$target_user"
        printf 'Group=%s\n' "$target_group"
        printf 'Environment=HOME=%s\n' "$target_home"
    } >"$tmp_dropin"
    chmod 0644 "$tmp_dropin"
    mv -- "$tmp_dropin" "$dropin_path"
fi

"${systemctl_cmd[@]}" daemon-reload
"${systemctl_cmd[@]}" enable "$UNIT_NAME" >/dev/null
"${systemctl_cmd[@]}" restart "$UNIT_NAME"

sleep 2
if ! "${systemctl_cmd[@]}" is-active --quiet "$UNIT_NAME"; then
    "${systemctl_cmd[@]}" status --no-pager --full "$UNIT_NAME" || true
    die "the relay service failed to start"
fi

if command -v nc >/dev/null 2>&1; then
    if ! nc -z -w 5 127.0.0.1 "$local_port" >/dev/null 2>&1; then
        "${systemctl_cmd[@]}" status --no-pager --full "$UNIT_NAME" || true
        die "the service is active but 127.0.0.1:$local_port did not accept a connection"
    fi
fi

note "Relay active: 127.0.0.1:$local_port -> au:127.0.0.1:$remote_port"
note "Connect an RDP client to 127.0.0.1:$local_port"
if [[ "$mode" == "user" ]]; then
    note "User service status: systemctl --user status $UNIT_NAME"
    note "It runs while your systemd user manager is active. For boot/without-login persistence, use --system."
else
    note "System service status: systemctl status $UNIT_NAME"
fi
