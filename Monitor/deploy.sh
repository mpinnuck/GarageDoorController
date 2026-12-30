#!/usr/bin/env bash
set -euo pipefail

if (( $# > 1 )); then
    echo "Usage: $0 [user@]host" >&2
    exit 2
fi

target=${1:-pi3a}
case "$target" in
    ''|-*)
        echo "Invalid SSH target" >&2
        exit 2
        ;;
esac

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
    if ! ssh "$target" "rm -f -- '$remote_dir/garage_monitor.py' '$remote_dir/garage-monitor.service' '$remote_dir/service'; rmdir -- '$remote_dir'"; then
        echo "Warning: could not remove remote staging directory $remote_dir" >&2
    fi
}
trap cleanup EXIT

scp "$script_dir/garage_monitor.py" "$script_dir/garage-monitor.service" "$target:$remote_dir/"
ssh -T "$target" sh -s -- "$remote_dir" <<'REMOTE'
set -eu
stage=$1
service_user=$(id -un)
case "$service_user" in
    ''|*[!a-zA-Z0-9_.-]*)
        echo "Unsupported service user: $service_user" >&2
        exit 1
        ;;
esac

if ! sudo -A true; then
    echo "Sudo authentication failed on the Pi. Configure passwordless sudo or a working sudo askpass helper." >&2
    exit 1
fi

if ! sudo -A test -s /etc/garage-monitor.env; then
    echo "Create a non-empty /etc/garage-monitor.env on the Pi before deploying." >&2
    exit 1
fi

sed "s/^User=pi$/User=$service_user/" "$stage/garage-monitor.service" > "$stage/service"
sudo -A install -d -m 755 /opt/garage-monitor
sudo -A install -m 644 "$stage/garage_monitor.py" /opt/garage-monitor/garage_monitor.py
sudo -A install -m 644 "$stage/service" /etc/systemd/system/garage-monitor.service
sudo -A systemctl daemon-reload
sudo -A systemctl enable garage-monitor.service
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
echo "Garage monitor deployed and active after 5 seconds as $service_user."
REMOTE
