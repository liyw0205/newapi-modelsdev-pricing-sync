import copy
from contextlib import closing
from datetime import datetime
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from configure_pricing_sync import configure
from pricing_sync import (PricingSync, SHANGHAI, SyncError, json_read, json_write,
                          make_plan, next_slot, schedule_slot, token_prices)
from model_status_server import refresh_seconds


def catalog(cost=None, output=None):
    return {"openai": {"models": {"test-model": {"id": "test-model",
            "cost": cost or {"input": 2, "output": 10, "cache_read": 0.2, "cache_write": 2.5},
            "modalities": {"output": output or ["text"]}}}}}


def entry(configured=None):
    return {"model_name": "test-model", "version": "test-version", "configured": configured or {}, "effective": {}}


class PlanTests(unittest.TestCase):
    def test_conversion(self):
        result = make_plan([entry({"AudioRatio": 2})], catalog(), {})
        self.assertEqual(result["changes"][0]["pricing"], {"ModelRatio": 1, "CompletionRatio": 5,
                         "CacheRatio": 0.1, "CreateCacheRatio": 1.25, "AudioRatio": 2})

    def test_unchanged(self):
        old = token_prices(catalog()["openai"]["models"]["test-model"])
        self.assertFalse(make_plan([entry(old)], catalog(), {})["changes"])

    def test_inherited_price_gets_explicit_configuration(self):
        current = entry()
        current["effective"] = {"ModelRatio": 1, "CompletionRatio": 5}
        self.assertEqual(len(make_plan([current], catalog(), {})["changes"]), 1)

    def test_missing_cache_is_preserved(self):
        result = make_plan([entry({"CacheRatio": 0.7})], catalog({"input": 2, "output": 0}), {})
        self.assertEqual(result["changes"][0]["pricing"]["CacheRatio"], 0.7)
        self.assertEqual(result["changes"][0]["pricing"]["CompletionRatio"], 0)

    def test_zero_negative_nan_and_boolean(self):
        for value in [0, -1, float("nan"), float("inf"), True, None]:
            with self.subTest(value=value):
                result = make_plan([entry()], catalog({"input": value, "output": 10}), {})
                self.assertFalse(result["changes"])

    def test_tiers_and_nontext(self):
        for source in [catalog({"input": 2, "output": 10, "tiers": [{"input": 4}]}),
                       catalog({"input": 2, "output": 10, "context_over_200k": {"input": 4}}),
                       catalog(output=["image"]), catalog(output=["text", "audio"])]:
            self.assertFalse(make_plan([entry()], source, {})["changes"])

    def test_expression_per_call_and_plugin_are_protected(self):
        for value in [{"ModelPrice": 0}, {"billing_setting.billing_mode": "tiered_expr"},
                      {"billing_setting.billing_expr": "p * 2"}, {"billing_setting.plugin_billing_expr": {"task": "1"}}]:
            self.assertFalse(make_plan([entry(value)], catalog(), {})["changes"])
            current = entry()
            current["effective"] = value
            self.assertFalse(make_plan([current], catalog(), {})["changes"])
        current = entry()
        current["plugin_variants"] = [{"plugin_key": "task"}]
        self.assertFalse(make_plan([current], catalog(), {})["changes"])

    def test_ambiguous_provider(self):
        source = catalog()
        source["anthropic"] = copy.deepcopy(source["openai"])
        source["anthropic"]["models"]["test-model"]["cost"]["input"] = 5
        self.assertFalse(make_plan([entry()], source, {})["changes"])
        result = make_plan([entry()], source, {"aliases": {"test-model": "openai/test-model"}})
        self.assertEqual(len(result["changes"]), 1)

    def test_no_fuzzy_matching(self):
        current = entry()
        current["model_name"] = "test-model-free"
        self.assertFalse(make_plan([current], catalog(), {})["changes"])

    def test_excluded_and_invalid_version(self):
        self.assertFalse(make_plan([entry()], catalog(), {"exclude_models": ["test-model"]})["changes"])
        current = entry()
        current.pop("version")
        self.assertFalse(make_plan([current], catalog(), {})["changes"])

    def test_schedule_timezone_boundaries(self):
        before = datetime(2026, 12, 12, 3, 59, 59, tzinfo=SHANGHAI)
        at = datetime(2026, 12, 12, 4, 0, tzinfo=SHANGHAI)
        self.assertEqual(schedule_slot(before).day, 11)
        self.assertEqual(next_slot(before), at)
        self.assertEqual(next_slot(at).day, 13)

    def test_refresh_is_at_least_30_minutes(self):
        for value in [None, "60", "0", "1800", "invalid"]:
            self.assertEqual(refresh_seconds({"enhancement_setting.model_status_refresh_seconds": value}), 1800)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.state = root / "state"
        self.config = root / "config.json"
        self.db = root / "one-api.db"
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("CREATE TABLE abilities (model TEXT)")
            conn.execute("INSERT INTO abilities VALUES ('test-model')")
        self.saved = entry({"AudioRatio": 3})
        self.patches = 0
        self.conflict = False
        self.bad_snapshot = False
        self.source_failure = False
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path == "/catalog":
                    payload = catalog()
                    status = 503 if owner.source_failure else 200
                else:
                    if self.headers.get("Authorization") != "Bearer test-token":
                        self.send_error(401)
                        return
                    payload = {"success": True, "data": {"entries": [] if owner.bad_snapshot else [owner.saved]}}
                    status = 200
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

            def do_PATCH(self):
                owner.patches += 1
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                change = payload["changes"][0]
                if owner.conflict or change["expected_version"] != owner.saved["version"]:
                    self.send_response(409)
                    self.end_headers()
                    return
                owner.saved["configured"] = change["pricing"]
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"success":true}')

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        base = "http://127.0.0.1:" + str(self.server.server_port)
        json_write(self.config, {"enabled": True, "api_base": base, "admin_token": "test-token",
                                "admin_user_id": 1, "source_url": base + "/catalog"})
        self.syncer = PricingSync(str(self.config), str(self.state), str(self.db))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def test_preview_apply_verification_and_idempotence(self):
        self.assertEqual(self.syncer.run()["changed"], 1)
        self.assertEqual(self.patches, 0)
        result = self.syncer.run(apply=True)
        self.assertEqual(result["updated"], 1)
        self.assertEqual(self.saved["configured"]["AudioRatio"], 3)
        self.assertTrue((self.state / result["backup"]).is_file())
        self.assertEqual(json_read(self.state / "last_run.json")["status"], "success")
        self.assertEqual(self.syncer.run(apply=True)["updated"], 0)
        self.assertEqual(self.patches, 1)
        self.assertNotIn("test-token", (self.state / "last_run.json").read_text())

    def test_conflict_does_not_retry_or_overwrite(self):
        old = copy.deepcopy(self.saved)
        self.conflict = True
        with self.assertRaisesRegex(SyncError, "409"):
            self.syncer.run(apply=True)
        self.assertEqual(self.patches, 1)
        self.assertEqual(self.saved, old)
        self.assertEqual(json_read(self.state / "last_run.json")["status"], "error")

    def test_source_failure_and_missing_snapshot_never_patch(self):
        self.source_failure = True
        with self.assertRaises(SyncError):
            self.syncer.run(apply=True)
        self.source_failure = False
        self.bad_snapshot = True
        with self.assertRaises(SyncError):
            self.syncer.run(apply=True)
        self.assertEqual(self.patches, 0)

    def test_disabled_and_concurrent_run(self):
        config = json_read(self.config)
        config["enabled"] = False
        json_write(self.config, config)
        with self.assertRaisesRegex(SyncError, "disabled"):
            self.syncer.run(apply=True)
        config["enabled"] = True
        json_write(self.config, config)
        import fcntl
        with open(self.state / "sync.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaisesRegex(SyncError, "another"):
                self.syncer.run(apply=True)
        self.assertEqual(self.patches, 0)


class ConfigurationTests(unittest.TestCase):
    def test_dedicated_token_and_idempotent_configuration(self):
        with tempfile.TemporaryDirectory() as temporary:
            db = Path(temporary) / "one-api.db"
            path = Path(temporary) / "config.json"
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("CREATE TABLE users (id INTEGER, role INTEGER, status INTEGER)")
                conn.execute("INSERT INTO users VALUES (1, 100, 1)")
                conn.execute("CREATE TABLE user_access_tokens (id INTEGER PRIMARY KEY, user_id INTEGER, name TEXT, "
                             "token_hash TEXT, token_hint TEXT, scopes TEXT, expires_at INTEGER, last_used_at INTEGER, "
                             "last_used_ip TEXT, created_at INTEGER)")
            configure(str(db), path, "setup")
            first = json_read(path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            configure(str(db), path, "setup")
            self.assertEqual(first, json_read(path))
            configure(str(db), path, "disable")
            self.assertFalse(json_read(path)["enabled"])
            with closing(sqlite3.connect(db)) as conn:
                rows = conn.execute("SELECT token_hash, scopes FROM user_access_tokens").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], hashlib.sha256(first["admin_token"].encode()).hexdigest())
            self.assertEqual(json.loads(rows[0][1]), ["option:read", "option:write"])


if __name__ == "__main__":
    unittest.main()
