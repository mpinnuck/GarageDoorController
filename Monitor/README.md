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
| Door left open | open longer than 20 min by day, 10 min 22:00-06:00; repeats hourly |
| Door movement not finishing | `doorMoving` true for 30 s or more |
| Obstruction flagged / control stuck pending | as reported by the controller |
| Low memory, weak Wi-Fi, running hot, clock off | `minFreeHeap` < 80 KB, RSSI < -80, CPU > 85 C, epoch differs from the Pi by > 5 min |

Each problem alerts once, sends a "Resolved" message when it clears, and repeats hourly
while it persists. If ntfy is unreachable, alerts are queued and sent when it returns.

## Install on pi3a

To deploy from your development machine, first create `/etc/garage-monitor.env` on
the Pi using `garage-monitor.env.example` and set `NTFY_TOPIC`. Then run:

    ./deploy.sh                    # SSH target: pi3a
    ./deploy.sh user@pi3a          # optional SSH user or host

The script installs the monitor and systemd service, running it as the SSH user.
It enables and restarts the service; it does not copy or overwrite the Pi's env
file. The SSH user needs sudo access (passwordless, or a working sudo askpass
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
