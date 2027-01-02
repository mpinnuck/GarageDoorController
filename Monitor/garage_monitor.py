#!/usr/bin/env python3
"""Garage door controller monitor.

Polls the controller's read-only GET /api/status and sends alerts to an ntfy
topic.  It never sends a control command and never needs the control token.

Run:      NTFY_TOPIC=your-topic python3 garage_monitor.py
Try it:   python3 garage_monitor.py --once --dry-run
Test ntfy: NTFY_TOPIC=your-topic python3 garage_monitor.py --test-notify

Standard library only (Python 3.8+).
"""
from __future__ import annotations

import argparse
import datetime
import http.client
import json
import os
import signal
import sys
import time
import urllib.error
import urllib.request
from collections import deque

VERSION = "1.4.0"

# =============================================================================
# CONFIG - edit these.  Env vars NTFY_TOPIC, NTFY_SERVER, GARAGE_STATUS_URL
# override the matching values below.
# =============================================================================

# --- Controller -------------------------------------------------------------
STATUS_URL = "http://192.168.1.176/api/status"   # use the IP; reserve it in the router
POLL_INTERVAL_S = 30            # seconds between polls
REQUEST_TIMEOUT_S = 5           # per-request timeout
FAILS_BEFORE_DOWN = 3           # consecutive failed polls before "offline" alert

# --- ntfy -------------------------------------------------------------------
NTFY_SERVER = "https://ntfy.sh"
# The topic is read from the NTFY_TOPIC environment variable (not stored here).
NTFY_TIMEOUT_S = 10
MAX_QUEUED_ALERTS = 50          # alerts held while ntfy is unreachable
# Unsent alerts are saved here so that they survive a restart.
QUEUE_FILE = os.path.expanduser("~/.local/state/garage-monitor/queue.json")
SEND_STARTUP_NOTICE = True      # one low-priority message when the monitor starts
HEARTBEAT_HOUR = 9              # daily problem check (Pi local time); -1 = off

# --- Door rules -------------------------------------------------------------
DOOR_OPEN_DAY_MIN = 0           # 0 disables the open-door alert during the day
DOOR_OPEN_NIGHT_MIN = 20        # ... and this at night
NIGHT_START_HOUR = 21           # night = 21:00 .. 06:00 (Pi local time)
NIGHT_END_HOUR = 6
DOOR_MOVING_MAX_S = 30          # doorMoving true for longer than this = stuck
CONTROL_PENDING_MAX_S = 30      # controlPending true for longer than this = stuck
ALERT_ON_OBSTRUCTION = True

# --- Controller health rules ------------------------------------------------
MIN_FREE_HEAP_BYTES = 80_000    # minFreeHeap below this = low memory
HEAP_CLEAR_MARGIN = 10_000      # must recover by this much to clear
RSSI_MIN_DBM = -80              # weaker than this = weak Wi-Fi
RSSI_CLEAR_MARGIN = 5
CPU_TEMP_MAX_C = 85
TEMP_CLEAR_MARGIN = 5
CLOCK_SKEW_MAX_S = 300          # controller epoch vs this Pi's clock
# uptimeMs is probably a 32-bit millis() that wraps at 49.7 days.  A drop from
# a value above this is treated as the wrap, not a reboot.
UPTIME_WRAP_THRESHOLD_MS = 4_200_000_000

# --- Repeats ----------------------------------------------------------------
REPEAT_ACTIVE_ALERT_MIN = 60    # re-send a still-active problem every N minutes; 0 = never

# =============================================================================


def log(msg: str) -> None:
    print(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def fmt_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s" if m < 5 else f"{m}m"
    return f"{s}s"


def is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


# -----------------------------------------------------------------------------
# ntfy sender with a small retry queue
# -----------------------------------------------------------------------------
class Notifier:
    def __init__(self, server: str, topic: str, dry_run: bool = False,
                 queue_file: str | None = None):
        self.server = server.rstrip("/")
        self.topic = topic
        self.dry_run = dry_run
        self.queue_file = queue_file
        self.queue: deque = deque(self._load())

    def _load(self) -> list:
        if not self.queue_file:
            return []
        try:
            with open(self.queue_file, encoding="utf-8") as f:
                items = [tuple(i) for i in json.load(f)
                         if isinstance(i, list) and len(i) == 5
                         and all(isinstance(v, str) for v in i[:4]) and is_number(i[4])]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, TypeError) as e:
            log(f"could not load queued alerts: {e}")
            return []
        return items[-MAX_QUEUED_ALERTS:]

    def _save(self) -> None:
        if not self.queue_file:
            return
        try:
            os.makedirs(os.path.dirname(self.queue_file) or ".", exist_ok=True)
            tmp = f"{self.queue_file}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(list(self.queue), f)
            os.replace(tmp, self.queue_file)
        except OSError as e:
            log(f"could not save queued alerts: {e}")

    def __call__(self, title: str, message: str, priority: str = "default", tags: str = "") -> None:
        if self.dry_run:
            log(f"[ALERT dry-run] ({priority}) {title}: {message}")
            return
        self.queue.append((title, message, priority, tags, time.time()))
        while len(self.queue) > MAX_QUEUED_ALERTS:
            self.queue.popleft()
        self._save()
        self.flush()

    def flush(self) -> None:
        while self.queue:
            title, message, priority, tags, ts = self.queue[0]
            if time.time() - ts > 60:
                message += f"\n(queued; event at {datetime.datetime.fromtimestamp(ts):%H:%M:%S})"
            try:
                self._post(title, message, priority, tags)
            except Exception as e:  # network down, ntfy down, etc.
                log(f"ntfy send failed, will retry: {e}")
                return
            self.queue.popleft()
            self._save()
            log(f"ntfy sent: {title}")

    def _post(self, title: str, message: str, priority: str, tags: str) -> None:
        headers = {
            "Title": title.encode("ascii", "replace").decode(),
            "Priority": priority,
        }
        if tags:
            headers["Tags"] = tags
        req = urllib.request.Request(
            f"{self.server}/{self.topic}", data=message.encode("utf-8"),
            headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=NTFY_TIMEOUT_S) as resp:
            resp.read()


# -----------------------------------------------------------------------------
# Monitor logic (pure: no network, easy to test)
# -----------------------------------------------------------------------------
class Monitor:
    def __init__(self, notify):
        self.notify = notify
        self.fails = 0
        self.down = False
        self.down_since_wall = None
        self.down_last_alert = None
        self.prev = None              # last good status dict
        self.active = {}              # condition name -> monotonic time of last alert
        self.moving_since = None
        self.pending_since = None
        self.open_since = None        # fallback if lastChangeAgoS is unknown
        self.heartbeat_day = None     # last day whose heartbeat is accounted for

    # ---- helpers -----------------------------------------------------------
    @staticmethod
    def is_night(wall: float) -> bool:
        h = datetime.datetime.fromtimestamp(wall).hour
        if NIGHT_START_HOUR > NIGHT_END_HOUR:
            return h >= NIGHT_START_HOUR or h < NIGHT_END_HOUR
        return NIGHT_START_HOUR <= h < NIGHT_END_HOUR

    def _repeat_due(self, name: str, mono: float) -> bool:
        return (REPEAT_ACTIVE_ALERT_MIN > 0
                and mono - self.active[name] >= REPEAT_ACTIVE_ALERT_MIN * 60)

    def _condition(self, name, active, mono, title, message, priority="high",
                   tags="warning", clear_message=None) -> None:
        was = name in self.active
        if active:
            if not was or self._repeat_due(name, mono):
                self.active[name] = mono
                self.notify(title, message, priority, tags)
        elif was:
            del self.active[name]
            self.notify(f"Resolved: {title}", clear_message or "Back to normal.",
                        "default", "white_check_mark")

    # ---- poll results ------------------------------------------------------
    def poll_failed(self, mono: float, wall: float, reason: str) -> None:
        self.fails += 1
        log(f"poll failed ({self.fails}/{FAILS_BEFORE_DOWN}): {reason}")
        if self.fails < FAILS_BEFORE_DOWN:
            return
        if not self.down:
            self.down = True
            self.down_since_wall = wall
            self.down_last_alert = mono
            when = datetime.datetime.fromtimestamp(wall).strftime("%H:%M")
            self.notify("Garage controller OFFLINE",
                        f"No response for {self.fails} polls ({reason}). Last seen before {when}.",
                        "high", "rotating_light")
        elif (REPEAT_ACTIVE_ALERT_MIN > 0
              and mono - self.down_last_alert >= REPEAT_ACTIVE_ALERT_MIN * 60):
            self.down_last_alert = mono
            self.notify("Garage controller still OFFLINE",
                        f"Down for {fmt_duration(wall - self.down_since_wall)} ({reason}).",
                        "high", "rotating_light")

    def poll_ok(self, st: dict, mono: float, wall: float) -> None:
        if self.down:
            self.notify("Garage controller back online",
                        f"Was unreachable for {fmt_duration(wall - self.down_since_wall)}.",
                        "default", "white_check_mark")
            self.down = False
        self.fails = 0

        self._check_reboot(st)
        self._check_door(st, mono, wall)
        self._check_health(st, mono, wall)
        self.prev = st

    def heartbeat(self, wall: float) -> None:
        if HEARTBEAT_HOUR < 0:
            return
        now = datetime.datetime.fromtimestamp(wall)
        due = now.date()
        if now.hour < HEARTBEAT_HOUR:
            due -= datetime.timedelta(days=1)
        first = self.heartbeat_day is None     # the startup notice covers this one
        if not first and due <= self.heartbeat_day:
            return
        self.heartbeat_day = due
        if first:
            return
        if not self.fails and self.prev and not self.active:
            return
        if self.down:
            message = "The controller is OFFLINE."
        elif self.fails:
            message = f"The latest controller poll failed ({self.fails} consecutive failures)."
        elif self.prev:
            message = (f"Door {self.prev.get('doorState', '?')}, controller up "
                       f"{fmt_duration((self.prev.get('uptimeMs') or 0) / 1000)}.")
        else:
            message = "No response from the controller yet."
        if self.active:
            message += f" Active problems: {', '.join(sorted(self.active))}."
        self.notify("Garage monitor daily check", message, "low", "eyes")

    # ---- checks ------------------------------------------------------------
    def _check_reboot(self, st: dict) -> None:
        p = self.prev
        if not p:
            return
        up, pup = st.get("uptimeMs"), p.get("uptimeMs")
        bc, pbc = st.get("bootCount"), p.get("bootCount")
        rebooted = False
        if is_number(up) and is_number(pup) and up < pup and pup < UPTIME_WRAP_THRESHOLD_MS:
            rebooted = True
        if is_number(bc) and is_number(pbc) and bc > pbc:   # a lower value = counter reset, ignore
            rebooted = True
        if rebooted:
            self.notify("Garage controller REBOOTED",
                        f"Reset reason: {st.get('resetReason', '?')}. Boot count {bc}. "
                        f"Up {fmt_duration((up or 0) / 1000)} since.",
                        "high", "arrows_counterclockwise")

    def _check_door(self, st: dict, mono: float, wall: float) -> None:
        closed = st.get("doorClosed")
        moving = bool(st.get("doorMoving"))
        state = st.get("doorState", "?")

        # Door left open
        prev = self.prev or {}
        changes, prev_changes = st.get("doorChanges"), prev.get("doorChanges")
        changed = is_number(changes) and is_number(prev_changes) and changes > prev_changes
        # Open on both polls but the counter rose: it closed and reopened in between.
        reclosed = changed and closed is False and prev.get("doorClosed") is False
        if closed is not False or reclosed:
            self.open_since = None
        if closed is False and self.open_since is None:
            self.open_since = mono
        ago = st.get("lastChangeAgoS")
        if is_number(ago) and ago >= 0:
            open_for = ago
        else:       # -1 until the door first moves after a controller restart
            open_for = mono - self.open_since if self.open_since is not None else 0
        night = self.is_night(wall)
        limit = DOOR_OPEN_NIGHT_MIN if night else DOOR_OPEN_DAY_MIN
        left_open = (closed is False and not moving and limit > 0
                     and open_for >= limit * 60)
        # Only an observed close resolves the alert; movement alone does not.
        if left_open or closed is True or reclosed:
            self._condition(
                "door_open", left_open, mono,
                "Garage door left open",
                f"Open for {fmt_duration(open_for)} (limit {limit} min, "
                f"{'night' if night else 'day'}). State: {state}.",
                "high", "garage",
                clear_message=f"Door closed since the alert. State: {state}.")

        # Moving too long
        stuck = "door_stuck" in self.active
        # A new movement restarts the timer, even if no poll saw the door at rest.
        new_movement = changed or {state, prev.get("doorState")} == {"Opening", "Closing"}
        if not moving:
            self.moving_since = None
        elif self.moving_since is None or (new_movement and not stuck):
            self.moving_since = mono
        moving_for = mono - self.moving_since if self.moving_since is not None else 0
        self._condition(
            "door_stuck", moving and (stuck or moving_for >= DOOR_MOVING_MAX_S), mono,
            "Garage door movement not finishing",
            f"doorMoving has been true for {fmt_duration(moving_for)}. State: {state}.",
            "urgent", "rotating_light",
            clear_message=f"Door state: {state}.")

        # Obstruction
        if ALERT_ON_OBSTRUCTION:
            self._condition(
                "obstruction", bool(st.get("obstruction")), mono,
                "Garage door obstruction flagged",
                f"The controller reports an obstruction. State: {state}.",
                "high", "warning")

        # Control command pending too long
        pending = bool(st.get("controlPending"))
        if pending:
            if self.pending_since is None:
                self.pending_since = mono
        else:
            self.pending_since = None
        pending_for = mono - self.pending_since if self.pending_since is not None else 0
        self._condition(
            "control_pending", pending and pending_for >= CONTROL_PENDING_MAX_S, mono,
            "Garage control command stuck pending",
            f"controlPending has been true for {fmt_duration(pending_for)}.",
            "high", "warning")

    def _check_health(self, st: dict, mono: float, wall: float) -> None:
        heap = st.get("minFreeHeap")
        if is_number(heap):
            was = "low_heap" in self.active
            limit = MIN_FREE_HEAP_BYTES + (HEAP_CLEAR_MARGIN if was else 0)
            self._condition("low_heap", heap < limit, mono, "Garage controller low memory",
                            f"Lowest free heap {int(heap)} bytes (limit {MIN_FREE_HEAP_BYTES}). "
                            f"Possible leak. Up {fmt_duration((st.get('uptimeMs') or 0) / 1000)}.",
                            "default", "warning")
        rssi = st.get("rssi")
        if is_number(rssi):
            was = "weak_wifi" in self.active
            limit = RSSI_MIN_DBM + (RSSI_CLEAR_MARGIN if was else 0)
            self._condition("weak_wifi", rssi < limit, mono, "Garage controller weak Wi-Fi",
                            f"RSSI {int(rssi)} dBm (limit {RSSI_MIN_DBM}).",
                            "default", "warning")
        temp = st.get("cpuTemperatureC")
        if is_number(temp):
            was = "hot_cpu" in self.active
            limit = CPU_TEMP_MAX_C - (TEMP_CLEAR_MARGIN if was else 0)
            self._condition("hot_cpu", temp > limit, mono, "Garage controller running hot",
                            f"CPU {temp:.1f} C (limit {CPU_TEMP_MAX_C} C).",
                            "default", "fire")
        epoch = st.get("epoch")
        if is_number(epoch) and epoch > 1_600_000_000:
            skew = abs(epoch - wall)
            self._condition("clock_skew", skew > CLOCK_SKEW_MAX_S, mono,
                            "Garage controller clock off",
                            f"Controller time differs from this Pi by {fmt_duration(skew)} "
                            f"(NTP problem on one of them).",
                            "low", "clock")


# -----------------------------------------------------------------------------
# Fetch + main loop
# -----------------------------------------------------------------------------
def fetch_status(url: str) -> dict:
    """GET only. Raises on any problem."""
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
        body = resp.read(65536)
    data = json.loads(body.decode("utf-8"))
    if not isinstance(data, dict) or "doorState" not in data:
        raise ValueError("unexpected response (no doorState)")
    return data


def poll_once(monitor: Monitor, url: str) -> bool:
    mono, wall = time.monotonic(), time.time()
    try:
        st = fetch_status(url)
    except (OSError, ValueError, http.client.HTTPException) as e:
        monitor.poll_failed(mono, wall, str(getattr(e, "reason", e)))
        return False
    monitor.poll_ok(st, mono, wall)
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description="Garage door controller monitor (ntfy alerts)")
    ap.add_argument("--version", action="version", version=f"garage-monitor {VERSION}")
    ap.add_argument("--url", help="status URL (overrides STATUS_URL)")
    ap.add_argument("--once", action="store_true", help="poll once and exit")
    ap.add_argument("--dry-run", action="store_true", help="print alerts instead of sending")
    ap.add_argument("--test-notify", action="store_true", help="send one test alert and exit")
    args = ap.parse_args()

    url = args.url or os.environ.get("GARAGE_STATUS_URL") or STATUS_URL
    server = os.environ.get("NTFY_SERVER") or NTFY_SERVER
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic and not args.dry_run:
        print("NTFY_TOPIC is not set (use an env file, or --dry-run).", file=sys.stderr)
        return 2

    # Only the long-running monitor owns the saved queue; one-off runs must not touch it.
    persist = not (args.dry_run or args.once or args.test_notify)
    notify = Notifier(server, topic, dry_run=args.dry_run,
                      queue_file=QUEUE_FILE if persist else None)
    if args.test_notify:
        notify("Garage monitor test", "If you can read this, ntfy works.", "default", "white_check_mark")
        return 0 if args.dry_run or not notify.queue else 1

    monitor = Monitor(notify)
    log(f"Garage monitor v{VERSION}: monitoring {url} every {POLL_INTERVAL_S}s")

    if args.once:
        ok = poll_once(monitor, url)
        if ok:
            s = monitor.prev
            log(f"OK door={s.get('doorState')} up={fmt_duration(s.get('uptimeMs', 0) / 1000)} "
                f"rssi={s.get('rssi')} heap_min={s.get('minFreeHeap')} cpu={s.get('cpuTemperatureC')}")
        return 0 if ok else 1

    stop = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))
    signal.signal(signal.SIGINT, lambda *_: stop.update(flag=True))

    first = True
    while not stop["flag"]:
        ok = poll_once(monitor, url)
        if first and SEND_STARTUP_NOTICE:
            s = monitor.prev
            if ok:
                notify("Garage monitor started",
                       f"Door {s.get('doorState')}, controller up "
                       f"{fmt_duration(s.get('uptimeMs', 0) / 1000)}, RSSI {s.get('rssi')} dBm.",
                       "low", "eyes")
            first = False
        monitor.heartbeat(time.time())
        notify.flush()
        for _ in range(POLL_INTERVAL_S * 2):      # sleep in small steps so SIGTERM is prompt
            if stop["flag"]:
                break
            time.sleep(0.5)
    log("Stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
