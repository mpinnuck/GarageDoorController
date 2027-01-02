#!/usr/bin/env python3
"""Tests for garage_monitor.py.  Run: python3 test_garage_monitor.py"""
import datetime
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import garage_monitor as gm

NOON = datetime.datetime(2026, 12, 29, 12, 0, 0).timestamp()
LATE = datetime.datetime(2026, 12, 29, 23, 0, 0).timestamp()


def status(**kw):
    s = {"doorClosed": True, "doorState": "Closed", "doorMoving": False, "flashMoving": False,
         "obstruction": False, "controlPending": False, "controlEnabled": True,
         "doorChanges": 118, "lastChangeAgoS": 21546, "uptimeMs": 1754155360,
         "epoch": int(NOON), "wifi": True, "rssi": -47, "bootCount": 0,
         "resetReason": "Software restart", "freeHeap": 171792, "minFreeHeap": 116144,
         "cpuTemperatureC": 60.1, "firmware": "4.6.0"}
    s.update(kw)
    return s


class Rec:
    def __init__(self):
        self.sent = []

    def __call__(self, title, msg, prio="default", tags=""):
        self.sent.append((title, msg, prio))

    def titles(self):
        return [t for t, _, _ in self.sent]


class MainTests(unittest.TestCase):
    def test_version_without_topic(self):
        with patch.object(sys, "argv", ["garage_monitor.py", "--version"]), \
             patch.dict(os.environ, {"NTFY_TOPIC": ""}), \
             patch("sys.stdout", new_callable=io.StringIO) as stdout:
            with self.assertRaises(SystemExit) as exc:
                gm.main()
        self.assertEqual(exc.exception.code, 0)
        self.assertEqual(stdout.getvalue().strip(), f"garage-monitor {gm.VERSION}")

    def test_version_in_startup_log(self):
        with patch.object(sys, "argv", ["garage_monitor.py", "--once", "--dry-run"]), \
             patch.object(gm, "poll_once", return_value=False), \
             patch.object(gm, "log") as log:
            self.assertEqual(gm.main(), 1)
        self.assertIn(f"Garage monitor v{gm.VERSION}:", log.call_args_list[0].args[0])


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.rec = Rec()
        self.m = gm.Monitor(self.rec)
        self.t = 1000.0

    def ok(self, wall=NOON, dt=30, **kw):
        self.t += dt
        kw.setdefault("epoch", int(wall))
        s = status(**kw)
        self.m.poll_ok(s, self.t, wall)

    def fail(self, dt=30):
        self.t += dt
        self.m.poll_failed(self.t, NOON, "timeout")

    def test_healthy_is_silent(self):
        for _ in range(10):
            self.ok()
        self.assertEqual(self.rec.sent, [])

    def test_offline_after_three_fails_then_recovery(self):
        self.ok()
        self.fail(); self.fail()
        self.assertEqual(self.rec.sent, [])
        self.fail()
        self.assertEqual(self.rec.titles(), ["Garage controller OFFLINE"])
        self.fail()                      # no duplicate
        self.assertEqual(len(self.rec.sent), 1)
        self.ok(uptimeMs=1754155360 + 200000)
        self.assertEqual(self.rec.titles()[-1], "Garage controller back online")

    def test_reboot_by_uptime_drop(self):
        self.ok()
        self.ok(uptimeMs=5000)
        self.assertIn("Garage controller REBOOTED", self.rec.titles())

    def test_reboot_by_bootcount(self):
        self.ok()
        self.ok(bootCount=1)
        self.assertIn("Garage controller REBOOTED", self.rec.titles())

    def test_bootcount_reset_to_zero_is_not_reboot(self):
        self.ok(bootCount=5)
        self.ok(bootCount=0)
        self.assertEqual(self.rec.sent, [])

    def test_uptime_wrap_is_not_reboot(self):
        self.ok(uptimeMs=4_294_900_000)
        self.ok(uptimeMs=30_000)
        self.assertEqual(self.rec.sent, [])

    def test_reboot_during_outage_detected(self):
        self.ok()
        for _ in range(3):
            self.fail()
        self.ok(uptimeMs=20000, bootCount=1)
        self.assertEqual(self.rec.titles().count("Garage controller REBOOTED"), 1)

    def test_door_open_day_threshold(self):
        self.ok(doorClosed=False, doorState="Open", lastChangeAgoS=19 * 60)
        self.assertEqual(self.rec.sent, [])
        self.ok(doorClosed=False, doorState="Open", lastChangeAgoS=21 * 60)
        self.assertEqual(self.rec.sent, [])
        self.ok(doorClosed=False, doorState="Open", lastChangeAgoS=22 * 60)
        self.assertEqual(len(self.rec.sent), 0)
        self.ok(doorClosed=True, doorState="Closed", lastChangeAgoS=5)
        self.assertEqual(self.rec.sent, [])

    def test_door_open_night_threshold(self):
        self.ok(wall=LATE, doorClosed=False, doorState="Open", lastChangeAgoS=21 * 60)
        self.assertEqual(self.rec.titles(), ["Garage door left open"])

    def test_door_open_repeat(self):
        self.ok(wall=LATE, doorClosed=False, doorState="Open", lastChangeAgoS=25 * 60)
        self.ok(wall=LATE, dt=gm.REPEAT_ACTIVE_ALERT_MIN * 60 + 1, doorClosed=False,
                doorState="Open", lastChangeAgoS=90 * 60)
        self.assertEqual(self.rec.titles().count("Garage door left open"), 2)

    def test_moving_not_flagged_as_open(self):
        self.ok(doorClosed=False, doorMoving=True, doorState="Opening", lastChangeAgoS=3600)
        self.assertNotIn("Garage door left open", self.rec.titles())

    def test_stuck_moving(self):
        self.ok(doorClosed=False, doorMoving=True, doorState="Opening", lastChangeAgoS=2)
        self.assertEqual(self.rec.sent, [])
        self.ok(dt=31, doorClosed=False, doorMoving=True, doorState="Opening", lastChangeAgoS=33)
        self.assertEqual(self.rec.titles(), ["Garage door movement not finishing"])

    def test_normal_move_is_silent(self):
        self.ok(doorClosed=False, doorMoving=True, doorState="Opening", lastChangeAgoS=2)
        self.ok(dt=14, doorClosed=False, doorState="Open", lastChangeAgoS=1)
        self.assertEqual(self.rec.sent, [])

    def test_obstruction_and_pending(self):
        self.ok(obstruction=True)
        self.assertEqual(self.rec.titles(), ["Garage door obstruction flagged"])
        self.ok(controlPending=True)
        self.ok(dt=31, controlPending=True)
        self.assertIn("Garage control command stuck pending", self.rec.titles())

    def test_heap_hysteresis(self):
        self.ok(minFreeHeap=70_000)
        self.assertEqual(self.rec.titles(), ["Garage controller low memory"])
        self.ok(minFreeHeap=85_000)       # above limit but inside margin: still active
        self.assertEqual(len(self.rec.sent), 1)
        self.ok(minFreeHeap=95_000)
        self.assertEqual(self.rec.titles()[-1], "Resolved: Garage controller low memory")

    def test_rssi_and_temp_and_clock(self):
        self.ok(rssi=-85)
        self.ok(cpuTemperatureC=90.0)
        self.ok(epoch=int(NOON) - 1000)
        t = self.rec.titles()
        self.assertIn("Garage controller weak Wi-Fi", t)
        self.assertIn("Garage controller running hot", t)
        self.assertIn("Garage controller clock off", t)

    def test_door_open_after_controller_restart(self):
        for _ in range(42):               # 30 s polls, just over 20 minutes
            self.ok(wall=LATE, doorClosed=False, doorState="Stopped", lastChangeAgoS=-1)
        self.assertEqual(self.rec.titles(), ["Garage door left open"])

    def test_open_alert_resolves_only_on_close(self):
        self.ok(wall=LATE, doorClosed=False, doorState="Open", lastChangeAgoS=25 * 60)
        self.ok(wall=LATE, doorClosed=False, doorState="Closing", doorMoving=True, lastChangeAgoS=1530)
        self.assertEqual(self.rec.titles(), ["Garage door left open"])
        # closed and reopened between polls
        self.ok(wall=LATE, doorClosed=False, doorState="Open", lastChangeAgoS=5, doorChanges=120)
        self.assertEqual(self.rec.titles()[-1], "Resolved: Garage door left open")

    def test_separate_movements_are_not_stuck(self):
        self.ok(doorClosed=False, doorMoving=True, doorState="Opening", lastChangeAgoS=2)
        self.ok(dt=31, doorClosed=False, doorMoving=True, doorState="Closing", lastChangeAgoS=33)
        self.ok(dt=31, doorClosed=False, doorMoving=True, doorState="Closing", doorChanges=120,
                lastChangeAgoS=2)
        self.assertEqual(self.rec.sent, [])

    def test_healthy_heartbeat_is_silent(self):
        self.ok()
        hour = 3600
        start = NOON - 4 * hour           # 08:00
        for offset in (0, 2 * hour, 3 * hour, 24 * hour, 26 * hour):
            self.m.heartbeat(start + offset)
        self.assertEqual(self.rec.sent, [])

    def test_unhealthy_heartbeat_once_a_day(self):
        hour = 3600
        start = NOON - 4 * hour
        self.m.heartbeat(start)
        self.ok(minFreeHeap=70_000)
        self.rec.sent.clear()
        for offset in (2 * hour, 3 * hour, 24 * hour, 26 * hour):
            self.m.heartbeat(start + offset)
        self.assertEqual(self.rec.titles(), ["Garage monitor daily check"] * 2)
        self.assertIn("Active problems: low_heap", self.rec.sent[0][1])

    def test_heartbeat_reports_failed_or_missing_status(self):
        hour = 3600
        start = NOON - 4 * hour
        cases = (
            ("missing", "No response from the controller yet."),
            ("failed", "latest controller poll failed"),
            ("offline", "controller is OFFLINE"),
        )
        for state, expected in cases:
            with self.subTest(state=state):
                rec = Rec()
                monitor = gm.Monitor(rec)
                monitor.heartbeat(start)
                if state != "missing":
                    monitor.poll_ok(status(), self.t, NOON)
                    for _ in range(1 if state == "failed" else gm.FAILS_BEFORE_DOWN):
                        monitor.poll_failed(self.t, NOON, "timeout")
                rec.sent.clear()
                monitor.heartbeat(start + 2 * hour)
                self.assertEqual(rec.titles(), ["Garage monitor daily check"])
                self.assertIn(expected, rec.sent[0][1])

    def test_heartbeat_after_healthy_day_reports_new_problem(self):
        hour = 3600
        start = NOON - 4 * hour
        self.m.heartbeat(start)
        self.ok()
        self.m.heartbeat(start + 2 * hour)
        self.ok(obstruction=True)
        self.rec.sent.clear()
        self.m.heartbeat(start + 3 * hour)
        self.assertEqual(self.rec.sent, [])
        self.m.heartbeat(start + 26 * hour)
        self.assertEqual(self.rec.titles(), ["Garage monitor daily check"])

    def test_is_night(self):
        self.assertTrue(gm.Monitor.is_night(LATE))
        self.assertFalse(gm.Monitor.is_night(NOON))
        self.assertTrue(gm.Monitor.is_night(datetime.datetime(2026, 12, 29, 21, 0).timestamp()))
        self.assertFalse(gm.Monitor.is_night(datetime.datetime(2026, 12, 29, 20, 59).timestamp()))
        self.assertTrue(gm.Monitor.is_night(datetime.datetime(2026, 12, 29, 5, 59).timestamp()))
        self.assertFalse(gm.Monitor.is_night(datetime.datetime(2026, 12, 29, 6, 0).timestamp()))


class FakeController(BaseHTTPRequestHandler):
    body = json.dumps(status()).encode()
    methods = []

    def do_GET(self):
        FakeController.methods.append(("GET", self.path))
        if self.path != "/api/status":
            self.send_response(404); self.end_headers(); return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(FakeController.body)

    def do_POST(self):
        FakeController.methods.append(("POST", self.path))
        self.send_response(500); self.end_headers()

    def log_message(self, *a):
        pass


class NtfyHandler(BaseHTTPRequestHandler):
    got = []

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        NtfyHandler.got.append((self.path, dict(self.headers), self.rfile.read(n).decode()))
        self.send_response(200); self.end_headers(); self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


class HttpTests(unittest.TestCase):
    def setUp(self):
        FakeController.methods.clear()
        NtfyHandler.got.clear()

    def serve(self, handler):
        srv = HTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return srv

    def test_fetch_is_get_only_and_ok(self):
        srv = self.serve(FakeController)
        url = f"http://127.0.0.1:{srv.server_port}/api/status"
        data = gm.fetch_status(url)
        self.assertEqual(data["doorState"], "Closed")
        self.assertEqual(FakeController.methods, [("GET", "/api/status")])

    def test_bad_response_rejected(self):
        FakeController.body = b'{"hello": 1}'
        srv = self.serve(FakeController)
        with self.assertRaises(ValueError):
            gm.fetch_status(f"http://127.0.0.1:{srv.server_port}/api/status")
        FakeController.body = json.dumps(status()).encode()

    def test_ntfy_send_and_queue(self):
        # unreachable first -> queued, then reachable -> delivered
        n = gm.Notifier("http://127.0.0.1:9", "topic-x")
        gm.NTFY_TIMEOUT_S = 1
        n("Hello", "queued msg", "high", "warning")
        self.assertEqual(len(n.queue), 1)
        srv = self.serve(NtfyHandler)
        n.server = f"http://127.0.0.1:{srv.server_port}"
        n.flush()
        self.assertEqual(len(n.queue), 0)
        path, hdrs, body = NtfyHandler.got[0]
        self.assertEqual(path, "/topic-x")
        self.assertEqual(hdrs["Priority"], "high")
        self.assertIn("queued msg", body)

    def test_truncated_reply_is_a_failed_poll(self):
        monitor = gm.Monitor(Rec())
        with patch.object(gm, "fetch_status", side_effect=http.client.IncompleteRead(b"")), \
             patch.object(gm, "log"):
            self.assertFalse(gm.poll_once(monitor, "http://unused"))
        self.assertEqual(monitor.fails, 1)

    def test_queue_survives_restart(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(gm, "log"):
            path = os.path.join(folder, "state", "queue.json")
            with patch.object(gm.Notifier, "_post", side_effect=OSError("down")):
                gm.Notifier("http://unused", "t", queue_file=path)("Saved", "body")
            with patch.object(gm.Notifier, "_post") as post:
                gm.Notifier("http://unused", "t", queue_file=path).flush()
            self.assertEqual(post.call_args.args[0], "Saved")
            self.assertEqual(len(gm.Notifier("http://unused", "t", queue_file=path).queue), 0)

    def test_non_ascii_title_safe(self):
        srv = self.serve(NtfyHandler)
        n = gm.Notifier(f"http://127.0.0.1:{srv.server_port}", "t")
        n("Caf\u00e9 \u2014 test", "x")
        self.assertEqual(len(n.queue), 0)


if __name__ == "__main__":
    unittest.main(verbosity=1)
