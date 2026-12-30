#!/usr/bin/env bash
set -euo pipefail

usage() {
    echo "Usage: $0 [--initial | --update] [user@]host" >&2
    exit 2
}

mode=update
selected_mode=
target=pi3a
target_set=
for arg in "$@"; do
    case "$arg" in
        --initial|--update)
            [[ -z "$selected_mode" ]] || usage
            mode=${arg#--}
            selected_mode=$mode
            ;;
        ''|-*) usage ;;
        *)
            [[ -z "$target_set" ]] || usage
            target=$arg
            target_set=1
            ;;
    esac
done

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
remote_dir=$(ssh "$target" 'mktemp -d /tmp/garage-monitor-deploy.XXXXXXXXXX')
case "$remote_dir" in
    /tmp/garage-monitor-deploy.*) ;;
    *)
        echo "Unexpected remote staging directory: $remote_dir" >&2
        exit 1
        ;;
esac
case "$remote_dir" in
    *[!a-zA-Z0-9/._-]*)
        echo "Invalid remote staging directory" >&2
        exit 1
        ;;
esac

cleanup() {
    if ! ssh "$target" "rm -f -- '$remote_dir/garage_monitor.py' '$remote_dir/garage-monitor.service' '$remote_dir/service' '$remote_dir/env' '$remote_dir/env-root'; rmdir -- '$remote_dir'"; then
        echo "Warning: could not remove remote staging directory $remote_dir" >&2
    fi
}
trap cleanup EXIT

if [[ "$mode" == initial ]]; then
    env_state=$(ssh "$target" 'sudo -A true || { echo "Sudo authentication failed on the Pi." >&2; exit 1; }; if sudo -A test -e /etc/garage-monitor.env; then echo present; else echo missing; fi')
    case "$env_state" in
        present) ;;
        missing)
            if [[ ! -s "$script_dir/.env" ]]; then
                echo "Create a non-empty local .env before initial deployment." >&2
                exit 1
            fi
            scp "$script_dir/.env" "$target:$remote_dir/env"
            ;;
        *)
            echo "Could not determine whether the Pi environment file exists." >&2
            exit 1
            ;;
    esac
    scp "$script_dir/garage_monitor.py" "$script_dir/garage-monitor.service" "$target:$remote_dir/"
else
    scp "$script_dir/garage_monitor.py" "$target:$remote_dir/"
fi

ssh -T "$target" sh -s -- "$remote_dir" "$mode" <<'REMOTE'
set -eu
stage=$1
mode=$2

if ! sudo -A true; then
    echo "Sudo authentication failed on the Pi. Configure passwordless sudo or a working sudo askpass helper." >&2
    exit 1
fi

if [ "$mode" = initial ] && ! sudo -A test -e /etc/garage-monitor.env; then
    if [ ! -s "$stage/env" ]; then
        echo "The Pi environment file is missing and no local .env was staged." >&2
        exit 1
    fi
    sudo -A install -m 600 "$stage/env" "$stage/env-root"
    sudo -A cp -n -p "$stage/env-root" /etc/garage-monitor.env
fi

if ! sudo -A test -s /etc/garage-monitor.env; then
    echo "Create a non-empty /etc/garage-monitor.env on the Pi before deploying; --initial copies a local .env only if the Pi file is missing." >&2
    exit 1
fi

if [ "$mode" = initial ]; then
    service_user=$(id -un)
    case "$service_user" in
        ''|*[!a-zA-Z0-9_.-]*)
            echo "Unsupported service user: $service_user" >&2
            exit 1
            ;;
    esac
    if ! grep -qx 'User=pi' "$stage/garage-monitor.service"; then
        echo "Service template does not contain the expected User=pi setting." >&2
        exit 1
    fi
    sed "s/^User=pi$/User=$service_user/" "$stage/garage-monitor.service" > "$stage/service"
    sudo -A install -d -m 755 /opt/garage-monitor
else
    if ! sudo -A test -f /opt/garage-monitor/garage_monitor.py || ! sudo -A test -f /etc/systemd/system/garage-monitor.service; then
        echo "The monitor or service is not installed on the Pi; run deploy.sh --initial first." >&2
        exit 1
    fi
fi

sudo -A install -m 644 "$stage/garage_monitor.py" /opt/garage-monitor/garage_monitor.py
if [ "$mode" = initial ]; then
    sudo -A install -m 644 "$stage/service" /etc/systemd/system/garage-monitor.service
    sudo -A systemctl daemon-reload
    sudo -A systemctl enable garage-monitor.service
fi
report_failure() {
    echo "Garage monitor did not remain active after deployment." >&2
    if ! sudo -A journalctl -u garage-monitor.service -n 20 --no-pager >&2; then
        echo "Could not read the garage monitor journal." >&2
    fi
}
if ! sudo -A systemctl restart garage-monitor.service; then
    report_failure
    exit 1
fi
if ! restarts_before=$(sudo -A systemctl show garage-monitor.service --property=NRestarts --value); then
    report_failure
    exit 1
fi
sleep 5
if ! restarts_after=$(sudo -A systemctl show garage-monitor.service --property=NRestarts --value); then
    report_failure
    exit 1
fi
if [ "$restarts_before" != "$restarts_after" ] || ! sudo -A systemctl is-active --quiet garage-monitor.service; then
    report_failure
    exit 1
fi
echo "Garage monitor deployed and active after 5 seconds."
REMOTE
