#!/opt/homebrew/opt/python@3.15/bin/python3.15
"""Unit and HTTP integration tests for fleet-api."""
from __future__ import annotations

import importlib.util
import json
import os
import plistlib
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("fleet_api_server", str(ROOT / "fleet-api" / "server.py"))
assert SPEC and SPEC.loader
srv = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(srv)


class FleetHostRows(unittest.TestCase):
    def test_count_thermal_and_compute_for_exact_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "fleet-snapshots").mkdir()
            (folder / "fleet-morning").mkdir()
            for name in ("desk", "desk2"):
                (folder / "fleet-snapshots" / f"{name}.json").write_text("{}")
            rows = [{"key": "thermal:desk", "status": "warn"},
                    {"key": "compute:desk:jobs", "status": "warn"},
                    {"key": "compute:desk:queue", "status": "pass"},
                    {"key": "thermal:desk2", "status": "fail"}]
            (folder / "fleet-morning/summary.json").write_text(json.dumps({"rows": rows}))
            store = srv.FleetDataStore(dict(srv.DEFAULT_CONFIG, home_dir=tmp, mac_sync_dir=tmp))
            hosts = store.build_hosts()["hosts"]
            self.assertEqual([(h["id"], h["fail_count"], h["warn_count"]) for h in hosts],
                             [("desk", 0, 2), ("desk2", 1, 0)])


class FleetAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.mac_sync = self.home / ".local/state/mac-sync"
        self.evidence = root / "evidence"
        self.ota = self.home / ".local/state/fleet-api/ota"

        (self.mac_sync / "fleet-morning").mkdir(parents=True)
        (self.mac_sync / "fleet-snapshots").mkdir(parents=True)
        (self.mac_sync / "storage-audit").mkdir(parents=True)
        (self.home / ".local/state/ai-capacity").mkdir(parents=True)
        (self.home / ".local/state/idrive-ingest").mkdir(parents=True)
        (self.home / ".local/state/gdrive-backup").mkdir(parents=True)
        (self.home / ".local/state/agent-mail").mkdir(parents=True)
        (self.home / ".local/state/cowork").mkdir(parents=True)
        (self.home / ".config/agentkit").mkdir(parents=True)
        (self.evidence / "audit/primary").mkdir(parents=True)
        self.ota.mkdir(parents=True)

        (self.mac_sync / "storage-audit/free-targets.tsv").write_text("primary\t500\t500\t100\n")
        (self.mac_sync / "fleet-morning/summary.json").write_text(json.dumps({
            "version": 1,
            "generated": 1795473000,
            "date": "2026-11-24",
            "ok": False,
            "counts": {"pass": 291, "warn": 42, "fail": 25},
            "cadence": {"text": "daily, next at 22:30Z"},
            "rows": [
                {"key": "disk:primary:internal", "status": "pass", "area": "disk", "name": "primary internal", "value": "250 GB", "datum": "ok", "detail": "ok"},
                {"key": "job:hub:demo", "status": "fail", "area": "job", "name": "hub demo", "value": "exit 1", "datum": "demo", "detail": "failed"},
            ],
        }))
        (self.mac_sync / "fleet-morning/agy-morning.md").write_text("1. Top item: test\n")
        (self.mac_sync / "fleet-snapshots/primary.json").write_text(json.dumps({
            "host": "primary",
            "collected_at": 1795472528,
            "reading": {
                "ok": True,
                "owner_active": False,
                "samples": [{"t": 1795472500, "chipC": 58.2, "thermal": "nominal", "cpu": 24.5, "memPressure": "Low", "load": [2.1, 2.0, 1.9], "batt": 80, "ac": True, "diskFreeGB": 251.0, "diskTotalGB": 1995.2}],
                "disks": [{"name": "internal", "mounted": True, "free_bytes": 251_000_000_000, "total_bytes": 1_995_000_000_000}],
                "syncthing": {"errors": 0, "out_of_sync": 0},
                "jobs": [{"label": "com.example.ok", "loaded": True, "exit": 0, "when": "every 5m", "state": "not running"}],
                "mail": [{"id": "1", "read": False}],
                "placement": {"generated": 1795473000, "ok": False, "violations": [{"host": "hub", "dataset": "Photos", "code": "offsite", "detail": "no offsite"}]},
            },
        }))
        (self.home / ".local/state/ai-capacity/shared.json").write_text(json.dumps({
            "generatedAt": "2026-11-23T23:01:00Z",
            "services": {"gemini": {"pools": [{"pool": "5h", "remainingPct": 98.0, "freshness": "fresh", "resetAt": "2026-11-24T02:32:27Z"}]}},
        }))
        (self.home / ".config/agentkit/paused-providers").write_text("# comment\nclaude\n")
        (self.home / ".local/state/idrive-ingest/status.json").write_text(json.dumps({"running": True, "progress": {"percent": 17.5, "sent_bytes": 100, "total_bytes": 500}}))
        (self.home / ".local/state/gdrive-backup/receipts.json").write_text(json.dumps({"home": {"running": True, "last_ok": 1795470000}}))
        (self.evidence / "check.json").write_text(json.dumps({"status": "fail", "value": "1 fail", "rows": []}))
        (self.evidence / "status.json").write_text(json.dumps({"status": "pass", "namespaces": {}}))
        (self.evidence / "audit/latest.json").write_text(json.dumps({"status": "fail"}))
        (self.evidence / "audit/primary/2026-11-24.json").write_text(json.dumps({"status": "fail", "counts": {"runs": 10}, "findings": [{"level": "fail", "rule": "silence", "text": "gap"}]}))
        (self.home / ".local/state/agent-mail/inbox.jsonl").write_text(json.dumps({"id": "msg-1", "at": "2026-11-24 07:00:00", "from": "primary", "project": "fleet", "text": "hello"}) + "\n")
        (self.home / ".local/state/cowork/board.json").write_text(json.dumps({"claims": []}))

        self.token = "a" * 64
        self.cfg = dict(srv.DEFAULT_CONFIG)
        self.cfg.update({
            "bind": "127.0.0.1",
            "port": 0,
            "public_base": "https://fleet.example.test:8444",
            "home_dir": str(self.home),
            "mac_sync_dir": str(self.mac_sync),
            "evidence_dir": str(self.evidence),
            "ota_dir": str(self.ota),
            "audit_log": str(self.home / ".local/state/fleet-api/actions.jsonl"),
            "mail_ack_file": str(self.home / ".local/state/fleet-api/mail-ack.json"),
            "snooze_file": str(self.home / ".local/state/fleet-api/snoozed.json"),
            "site_config": str(self.home / ".config/fleet/site.json"),
            "remote_action_hosts": ["primary"],
            "agent_mail_bin": "",
            "bundle_id": "org.example.fleet",
            "app_title": "Fleet",
        })
        (self.home / ".config/fleet").mkdir(parents=True, exist_ok=True)
        (self.home / ".config/fleet/site.json").write_text(json.dumps({
            "hub": "hub",
            "primary": "primary",
            "job_label_prefixes": ["example"],
        }))
        self.cfg["drive_places_file"] = str(self.home / ".config/fleet/drive-places.json")
        self.cfg["drive_plan_file"] = str(self.home / ".local/state/fleet-api/drive-plan.json")
        self.cfg["music_stations_file"] = str(self.home / "stations.json")
        store = srv.FleetDataStore(self.cfg)
        self.server = srv.FleetHTTPServer(("127.0.0.1", 0), store, self.token, self.cfg)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, path: str, method: str = "GET", body: dict | None = None, token: str | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read()

    def test_service_directory_joins_definitions_to_allowlisted_observations(self):
        registry = self.mac_sync / "registry"
        (registry / "hosts").mkdir(parents=True)
        (registry / "jobs.tsv").write_text("a.job\thub\tMedia sync\tmedia\t2027-01-01\n"
                                           "missing.job\thub\tNo sample\tmedia\t\n")
        (registry / "descriptions.tsv").write_text("media\tapp\tactive\tOffline playback\n")
        (registry / "hosts/hub.json").write_text(json.dumps({
            "host": "hub", "at": "2026-11-24 11:07", "repos": {"private": "hidden"},
            "jobs": {"a.job": {"loaded": True, "pid": "-", "status": "0", "when": "daily 02:00Z",
                               "cmd": "private argument"},
                     "extra.job": {"loaded": False}}
        }))
        (registry / "hosts/partial.json").write_text("{")
        code, _ = self._req("/v1/services")
        self.assertEqual(code, 401)
        code, raw = self._req("/v1/services", token=self.token)
        self.assertEqual(code, 200)
        doc = json.loads(raw)
        self.assertTrue(doc["catalogAvailable"])
        self.assertEqual(doc["projects"], {"media": "Offline playback"})
        self.assertEqual(doc["observations"], {"hub": "2026-11-24 11:07"})
        jobs = {row["label"]: row for row in doc["services"]}
        self.assertEqual(jobs["a.job"]["observed"]["hub"], {"state": "idle", "schedule": "daily 02:00Z"})
        self.assertEqual(jobs["a.job"]["project"], "media")
        self.assertEqual(jobs["missing.job"]["observed"], {})
        self.assertEqual(jobs["extra.job"]["observed"]["hub"]["state"], "unloaded")
        self.assertNotIn("private", str(raw))

    def test_auth_required_and_ota_silent_404(self) -> None:
        code, _ = self._req("/v1/overview")
        self.assertEqual(code, 401)
        code, body = self._req("/v1/ota/manifest.plist?t=wrong")
        self.assertEqual(code, 404)
        self.assertEqual(body, b"")

    def test_read_endpoints_return_expected_shapes(self) -> None:
        for ep in ("/v1/health", "/v1/overview", "/v1/hosts", "/v1/morning", "/v1/capacity", "/v1/backups", "/v1/security", "/v1/mail"):
            code, raw = self._req(ep, token=self.token)
            self.assertEqual(code, 200, ep)
            doc = json.loads(raw.decode("utf-8"))
            self.assertIsInstance(doc, dict)

        _, raw = self._req("/v1/overview", token=self.token)
        ov = json.loads(raw.decode("utf-8"))
        self.assertEqual(ov["counts"]["fail"], 25)
        self.assertEqual(ov["hosts"][0]["disk_free_gb"], 251.0)
        self.assertEqual(ov["backups"]["idrive"]["percent"], 17.5)
        self.assertEqual(ov["unread_mail"], 1)

    def test_ota_manifest_and_ipa_download(self) -> None:
        (self.ota / "Fleet.ipa").write_bytes(b"PK-FAKE-IPA")
        code, xml_bytes = self._req(f"/v1/ota/manifest.plist?t={self.token}")
        self.assertEqual(code, 200)
        pl = plistlib.loads(xml_bytes)
        self.assertEqual(pl["items"][0]["metadata"]["bundle-identifier"], "org.example.fleet")
        code, ipa = self._req(f"/v1/ota/Fleet.ipa?t={self.token}")
        self.assertEqual(code, 200)
        self.assertEqual(ipa, b"PK-FAKE-IPA")

    def test_ota_links_use_only_configured_https_origin(self):
        code, xml = self._req("/v1/ota/manifest.plist", token=self.token)
        self.assertEqual(code, 200)
        asset = plistlib.loads(xml)["items"][0]["assets"][0]
        self.assertTrue(asset["url"].startswith(self.cfg["public_base"] + "/v1/ota/"))
        for invalid in ("", srv.DEFAULT_CONFIG["public_base"], "http://fleet.example.test"):
            with self.subTest(origin=invalid):
                self.cfg["public_base"] = invalid
                code, raw = self._req("/v1/ota/install", token=self.token)
                self.assertEqual(code, 503)
                self.assertNotIn(self.token.encode(), raw)

    def test_nonlocal_binding_refused_before_loading_credentials(self):
        from unittest.mock import patch
        with patch.object(srv, "load_config", return_value={"bind": "0.0.0.0"}), \
             patch.object(srv, "load_token") as load:
            with self.assertRaises(SystemExit):
                srv.main(["serve"])
            load.assert_not_called()

    def test_job_prefixes_require_explicit_namespace(self):
        store = self.server.store
        for prefixes, label, allowed in [
            ([], "com.example.worker", False),
            (None, "com.example.worker", False),
            ("example", "com.example.worker", False),
            (["example"], "com.example.worker", True),
            (["example"], "example.worker", True),
            (["example"], "info.example.worker", True),
            (["example"], "com.exampletools.worker", False),
            (["com.example"], "com.example.worker", True),
        ]:
            with self.subTest(prefixes=prefixes, label=label):
                store.site_config_path.write_text(json.dumps({"job_label_prefixes": prefixes}))
                self.assertEqual(store._is_allowed_job_label(label), allowed)

    def test_actions_voice_note_and_provider_pause(self) -> None:
        code, raw = self._req("/v1/actions/voice-note", method="POST", body={"text": "test dictation"}, token=self.token)
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["recorded"])
        self.assertIn("test dictation", (self.mac_sync / "VOICE-INBOX.md").read_text())

        code, raw = self._req("/v1/actions/provider-pause", method="POST", body={"provider": "zai", "paused": True}, token=self.token)
        self.assertEqual(code, 200)
        self.assertIn("zai", json.loads(raw)["list"])

        code, _ = self._req("/v1/actions/provider-pause", method="POST", body={"provider": "gemini", "paused": True}, token=self.token)
        self.assertEqual(code, 400)

    def test_mail_ack_single_and_all(self) -> None:
        code, raw = self._req("/v1/mail", token=self.token)
        self.assertEqual(code, 200)
        mail_doc = json.loads(raw)
        self.assertEqual(mail_doc["unread_total"], 1)
        self.assertFalse(mail_doc["messages"][0]["read"])

        # Add an inbox message matching the snapshot item ID + a future unread item
        msg_1 = {"id": "1", "at": 1795472500, "from": "hub", "project": "fleet", "text": "older item"}
        msg_2 = {"id": "2", "at": 1795472600, "from": "hub", "project": "fleet", "text": "newer item"}
        inbox_path = self.home / ".local/state/agent-mail/inbox.jsonl"
        inbox_path.write_text(json.dumps(msg_1) + "\n" + json.dumps(msg_2) + "\n")

        # Single-ID ack marks id "1" read and clears host snapshot unread count
        code, raw = self._req("/v1/actions/mail-ack", method="POST", body={"ids": ["1"]}, token=self.token)
        self.assertEqual(code, 200)
        ack1 = json.loads(raw)
        self.assertTrue(ack1["ok"])
        self.assertEqual(ack1["unread_total"], 0)

        _, raw = self._req("/v1/mail", token=self.token)
        mail_after_1 = json.loads(raw)
        by_id = {m["id"]: m for m in mail_after_1["messages"]}
        self.assertTrue(by_id["1"]["read"])
        self.assertFalse(by_id["2"]["read"])

        # Add a second unread entry in host snapshot and test ack-all
        snap_path = self.mac_sync / "fleet-snapshots/primary.json"
        snap = json.loads(snap_path.read_text())
        snap["reading"]["mail"].append({"id": "2", "at": 1795472600, "read": False})
        snap_path.write_text(json.dumps(snap))

        code, raw = self._req("/v1/actions/mail-ack", method="POST", body={"all": True}, token=self.token)
        self.assertEqual(code, 200)
        ack_all = json.loads(raw)
        self.assertTrue(ack_all["ok"])
        self.assertEqual(ack_all["unread_total"], 0)

        _, raw = self._req("/v1/overview", token=self.token)
        self.assertEqual(json.loads(raw)["unread_mail"], 0)

        # A brand-new message arriving later surfaces cleanly as unread
        future_epoch = int(time.time()) + 3600
        snap["reading"]["mail"].append({"id": "msg-future", "at": future_epoch, "read": False})
        snap_path.write_text(json.dumps(snap))
        _, raw = self._req("/v1/mail", token=self.token)
        self.assertEqual(json.loads(raw)["unread_total"], 1)

    def test_snooze_validation_and_action_guards(self) -> None:
        # Snooze one failing morning row -> excluded from active fail count and marked snoozed_until
        code, raw = self._req("/v1/actions/snooze", method="POST", body={"key": "job:hub:demo", "hours": 24, "note": "known"}, token=self.token)
        self.assertEqual(code, 200)
        snz = json.loads(raw)
        self.assertTrue(snz["ok"])
        self.assertTrue(snz["until"])

        _, ov_raw = self._req("/v1/overview", token=self.token)
        ov = json.loads(ov_raw)
        self.assertEqual(ov["snoozed_count"], 1)
        self.assertEqual(ov["action_hosts"], ["hub", "primary"])
        self.assertEqual(ov["counts"]["fail"], 24)
        self.assertEqual(ov["counts"]["pass"], 291)

        _, mo_raw = self._req("/v1/morning", token=self.token)
        mo = json.loads(mo_raw)
        self.assertEqual(mo["snoozed_count"], 1)
        by_key = {r["key"]: r for r in mo["rows"]}
        self.assertIsNotNone(by_key["job:hub:demo"]["snoozed_until"])

        # Unsnooze restores active fail count
        code, _ = self._req("/v1/actions/snooze", method="POST", body={"key": "job:hub:demo", "clear": True}, token=self.token)
        self.assertEqual(code, 200)
        _, mo2_raw = self._req("/v1/morning", token=self.token)
        self.assertEqual(json.loads(mo2_raw)["counts"]["fail"], 25)

        # Disallowed hosts / unsafe labels / invalid actions are rejected
        code, _ = self._req("/v1/job-log?host=laptop&label=com.example.ok", token=self.token)
        self.assertEqual(code, 403)
        code, _ = self._req("/v1/job-log?host=hub&label=com.apple.Finder", token=self.token)
        self.assertEqual(code, 403)
        code, _ = self._req("/v1/actions/job-kickstart", method="POST", body={"host": "laptop", "label": "com.example.ok"}, token=self.token)
        self.assertEqual(code, 403)
        code, _ = self._req("/v1/actions/job-kickstart", method="POST", body={"host": "hub", "label": "../bad"}, token=self.token)
        self.assertEqual(code, 400)
        code, _ = self._req("/v1/actions/host-action", method="POST", body={"host": "hub", "kind": "wipe-disk"}, token=self.token)
        self.assertEqual(code, 400)
        code, _ = self._req("/v1/actions/host-action", method="POST", body={"host": "laptop", "kind": "snapshot"}, token=self.token)
        self.assertEqual(code, 403)
        code, _ = self._req("/v1/actions/dispatch-fix", method="POST", body={"to": "bad target!", "prompt": "fix"}, token=self.token)
        self.assertEqual(code, 400)

        # Verify local plist missing returns clean 404 on allowed host/label
        code, _ = self._req("/v1/job-log?host=hub&label=com.example.missing", token=self.token)
        self.assertEqual(code, 404)

        # Verify local job-log reads plist stderr path when present in self.home
        agents = self.home / "Library/LaunchAgents"
        agents.mkdir(parents=True, exist_ok=True)
        log_file = self.home / ".local/state/sample.err.log"
        log_file.write_text("line1\nValueError: sample failure\n")
        (agents / "com.example.sample.plist").write_bytes(plistlib.dumps({
            "Label": "com.example.sample",
            "StandardErrorPath": str(log_file),
        }))
        code, raw = self._req("/v1/job-log?host=hub&label=com.example.sample&lines=20", token=self.token)
        self.assertEqual(code, 200)
        doc = json.loads(raw)
        self.assertTrue(doc["ok"])
        self.assertIn("ValueError: sample failure", doc["stderr"])

    def test_log_message_includes_forwarded_ip_user_ua_and_redacts_token(self) -> None:
        import io
        from contextlib import redirect_stderr

        buf = io.StringIO()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/v1/health?t=supersecrettoken123",
            headers={
                "X-Forwarded-For": "203.0.113.42, 100.64.0.1",
                "Tailscale-User-Login": "owner@example.com",
                "User-Agent": 'ProbeBot/1.0 "evil"',
            },
        )
        with redirect_stderr(buf):
            try:
                urllib.request.urlopen(req, timeout=5).close()
            except urllib.error.HTTPError as exc:
                exc.close()
        logged = buf.getvalue()
        self.assertIn("ip=203.0.113.42", logged)
        self.assertIn("user=owner@example.com", logged)
        self.assertIn('ua="ProbeBot/1.0 evil"', logged)
        self.assertIn("?t=REDACTED", logged)
        self.assertNotIn("supersecrettoken123", logged)

    def test_drive_brief_priority_calendar_routines_and_shuffle(self) -> None:
        # Unauthenticated request denied
        code, _ = self._req("/v1/drive/brief")
        self.assertEqual(code, 401)

        places_path = Path(self.cfg["drive_places_file"])
        places_path.write_text(json.dumps({
            "default_volume": 0.42,
            "places": {
                "home": {"name": "Home", "query": "10 Home St", "lat": -31.9505, "lon": 115.8605, "radius_m": 400},
                "work": {"name": "North Clinic", "query": "200 Hospital Ave", "lat": -31.9100, "lon": 115.8700, "radius_m": 400},
            },
            "routines": [
                {"days": ["mon", "tue", "wed", "thu", "fri"], "start_hour": 6, "end_hour": 10, "place_id": "work", "when_near": "home"},
            ],
            "music_schedule": {
                "morning": ["alt", "new"],
                "evening": ["chill", "late-wire"],
            },
        }))
        Path(self.cfg["music_stations_file"]).write_text(json.dumps({
            "stations": [
                {"id": "alt", "name": "Alt"},
                {"id": "new", "name": "New music"},
                {"id": "chill", "name": "Chill"},
                {"id": "late-wire", "name": "Late wire"},
            ]
        }))

        # Routine matches weekday morning near home
        code, raw = self._req("/v1/drive/brief?lat=-31.9506&lon=115.8604&hour=8&dow=0", token=self.token)
        self.assertEqual(code, 200)
        doc = json.loads(raw)
        self.assertEqual(doc["destination"]["source"], "routine")
        self.assertEqual(doc["destination"]["name"], "North Clinic")
        self.assertTrue(doc["waze_url"].startswith("waze://?ll=-31.910000,115.870000"))
        self.assertEqual(doc["volume"], 0.42)
        self.assertEqual(doc["volume_pct"], 42)
        self.assertIn(doc["music"]["station_id"], ("alt", "new"))

        # Already at work -> routine suppressed, returns home instead
        code, raw = self._req("/v1/drive/brief?lat=-31.9101&lon=115.8701&hour=8&dow=0", token=self.token)
        doc_away = json.loads(raw)
        self.assertEqual(doc_away["destination"]["source"], "return_home")
        self.assertEqual(doc_away["destination"]["name"], "Home")

        # Virtual calendar location is ignored, falls back to routine or plain waze
        code, raw = self._req("/v1/drive/brief?event_title=Sync&event_location=https%3A%2F%2Fzoom.us%2Fj%2F123&hour=20&dow=5", token=self.token)
        doc_virt = json.loads(raw)
        self.assertIsNone(doc_virt["destination"])
        self.assertEqual(doc_virt["waze_url"], "waze://")

        # Physical calendar location takes precedence over routine
        code, raw = self._req("/v1/drive/brief?lat=-31.9506&lon=115.8604&hour=8&dow=0&event_title=Dentist&event_location=45%20Bay%20Rd", token=self.token)
        doc_cal = json.loads(raw)
        self.assertEqual(doc_cal["destination"]["source"], "calendar")
        self.assertEqual(doc_cal["destination"]["name"], "Dentist")
        self.assertEqual(doc_cal["waze_url"], "waze://?q=45%20Bay%20Rd&navigate=yes")

        # Shuffle advances music choice
        _, s1 = self._req("/v1/drive/brief?hour=8&dow=0&shuffle=1", token=self.token)
        _, s2 = self._req("/v1/drive/brief?hour=8&dow=0&shuffle=1", token=self.token)
        self.assertNotEqual(json.loads(s1)["music"]["station_id"], json.loads(s2)["music"]["station_id"])

        # Drive plan override beats calendar and routine, clamps volume, and clears cleanly
        code, raw = self._req(
            "/v1/actions/drive-plan",
            method="POST",
            body={"destination_name": "Coffee", "destination_query": "1 Bean Ln", "station_id": "chill", "volume_pct": 99, "ttl_hours": 4},
            token=self.token,
        )
        self.assertEqual(code, 200)
        ovr = json.loads(raw)
        self.assertTrue(ovr["ok"])
        self.assertEqual(ovr["brief"]["destination"]["source"], "override")
        self.assertEqual(ovr["brief"]["music"]["station_id"], "chill")
        self.assertEqual(ovr["brief"]["volume"], 0.85)
        self.assertEqual(ovr["brief"]["volume_pct"], 85)

        _, cal_ovr = self._req("/v1/drive/brief?event_title=Dentist&event_location=45%20Bay%20Rd", token=self.token)
        self.assertEqual(json.loads(cal_ovr)["destination"]["source"], "override")

        # Expired override is ignored
        plan_path = Path(self.cfg["drive_plan_file"])
        expired = json.loads(plan_path.read_text())
        expired["expires_at"] = int(time.time()) - 10
        plan_path.write_text(json.dumps(expired))
        _, after_exp = self._req("/v1/drive/brief?hour=20&dow=5", token=self.token)
        self.assertIsNone(json.loads(after_exp)["destination"])

        code, _ = self._req("/v1/actions/drive-plan", method="POST", body={"clear": True}, token=self.token)
        self.assertEqual(code, 200)

        # Custom stations inside drive-places.json override music_stations_file
        places_doc = json.loads(places_path.read_text())
        places_doc["stations"] = [{"id": "dance", "name": "Dance"}, {"id": "chill", "name": "Chill"}]
        places_doc["music_schedule"] = {"afternoon": ["dance"]}
        places_path.write_text(json.dumps(places_doc))
        code, raw = self._req("/v1/drive/brief?hour=15&dow=2", token=self.token)
        self.assertEqual(code, 200)
        cust = json.loads(raw)
        self.assertEqual(cust["music"]["station_id"], "dance")
        self.assertEqual(cust["music"]["station_name"], "Dance")


if __name__ == "__main__":
    unittest.main()
