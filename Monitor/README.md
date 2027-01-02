# Garage controller monitor

Runs on pi3a. Polls the controller's read-only `GET /api/status` every 30 s and sends
alerts to your ntfy topic. It never sends a control command and never needs the control
token. Standard library only (Python 3.8+). Thresholds are in the CONFIG block at the top
of `garage_monitor.py`.

## Alerts

| Alert | When |
|---|---|
| Controller OFFLINE / back online | 3 failed polls in a row / first good poll after |
| Controller REBOOTED | `bootCount` rises, or `uptimeMs` drops (a drop from near the 32-bit limit is treated as the wrap, not a reboot) |
| Door left open | disabled by day, open longer than 20 min from 21:00-06:00; repeats hourly; resolved only when the door closes |
| Door movement not finishing | `doorMoving` true for 30 s or more in one movement |
| Daily check | low-priority alert at 09:00 if the latest poll failed, no controller response has been received, or a problem is active (`HEARTBEAT_HOUR`; -1 turns it off). Healthy checks are silent |
| Obstruction flagged / control stuck pending | as reported by the controller |
| Low memory, weak Wi-Fi, running hot, clock off | `minFreeHeap` < 80 KB, RSSI < -80, CPU > 85 C, epoch differs from the Pi by > 5 min |

Each problem alerts once, sends a "Resolved" message when it clears, and repeats hourly
while it persists. If ntfy is unreachable, alerts are queued and sent when it returns.
The queue is saved in `~/.local/state/garage-monitor/queue.json` (home of the service
user), so it survives restarts and deploys.
Because healthy checks are silent, they cannot confirm that the monitor itself is running.

## Install on pi3a

For first-time setup, create a local `.env` using `garage-monitor.env.example`
and set `NTFY_TOPIC`. Then deploy from your development machine:

    ./deploy.sh --initial              # SSH target: pi3a
    ./deploy.sh --initial user@pi3a    # optional SSH user or host

Initial deployment installs and enables the systemd service, running it as the
SSH user. It copies the local `.env` to `/etc/garage-monitor.env` only if that
file is missing; an existing file is never overwritten and must be non-empty.

For later code updates, run `./deploy.sh` (or `./deploy.sh --update`). This
updates only the monitor code and restarts the existing service; it does not
change the service or environment file. Use `--initial` to install an updated
service file.

The SSH user needs sudo access (passwordless, or a working sudo askpass
configuration on the Pi). After restarting, the script checks that the service
remains active for five seconds and prints recent journal entries if it fails.

Alternatively, install manually on the Pi:

    sudo mkdir -p /opt/garage-monitor
    sudo cp garage_monitor.py /opt/garage-monitor/
    sudo cp garage-monitor.env.example /etc/garage-monitor.env   # edit the topic
    sudo chmod 600 /etc/garage-monitor.env
    sudo cp garage-monitor.service /etc/systemd/system/          # set User= first
    sudo systemctl daemon-reload && sudo systemctl enable --now garage-monitor
    journalctl -u garage-monitor -f

Try it first:

    python3 garage_monitor.py --version             # show the monitor version
    python3 garage_monitor.py --once --dry-run      # one poll, prints what it sees
    NTFY_TOPIC=... python3 garage_monitor.py --test-notify

The Pi's timezone must be Sydney (`timedatectl`) or the day/night door limit is wrong.

The monitor also logs its version at startup.

Tests: `python3 test_garage_monitor.py` (no external network needed).
