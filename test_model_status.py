import json
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch

import model_status_server as status


class ChannelStatusTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript('''
            CREATE TABLE options (key TEXT, value TEXT);
            CREATE TABLE channels (id INTEGER, name TEXT, status INTEGER, model_mapping TEXT);
            CREATE TABLE abilities ("group" TEXT, model TEXT, channel_id INTEGER, enabled INTEGER);
            CREATE TABLE logs (
                id INTEGER PRIMARY KEY, model_name TEXT, "group" TEXT, channel_id INTEGER,
                type INTEGER, created_at INTEGER, quota INTEGER, prompt_tokens INTEGER,
                completion_tokens INTEGER, use_time INTEGER, is_stream INTEGER,
                content TEXT, other TEXT
            );
            INSERT INTO channels VALUES
                (1, 'Alpha', 1, '{"test-model":"upstream-test"}'),
                (2, 'Beta', 1, '{}'), (3, 'Idle', 1, '{}'), (4, 'Off', 2, '{}');
            INSERT INTO abilities VALUES
                ('default', 'test-model', 1, 1), ('default', 'test-model', 2, 1),
                ('default', 'test-model', 3, 1), ('default', 'test-model', 4, 0),
                ('vip', 'test-model', 1, 1), ('default', 'hidden-model', 1, 1);
        ''')
        self.conn.executemany("INSERT INTO options VALUES (?, ?)", [
            ("enhancement_setting.model_status_request_count_hide_threshold", "2"),
            ("enhancement_setting.model_status_ignore_error_keywords_enabled", "true"),
            ("enhancement_setting.model_status_ignored_error_keywords", '["ignore-me"]'),
        ])
        self.now = 2_000_000_000
        self.log(1, status.LOG_TYPE_CONSUME, completion=100, frt=1000)
        self.log(1, status.LOG_TYPE_ERROR)
        self.log(2, status.LOG_TYPE_CONSUME, completion=300, frt=3000)
        self.log(2, status.LOG_TYPE_ERROR, content="ignore-me")
        self.log(4, status.LOG_TYPE_ERROR)
        self.log(99, status.LOG_TYPE_ERROR)
        for _ in range(3):
            self.log(1, status.LOG_TYPE_CONSUME, group="vip")
        self.log(1, status.LOG_TYPE_CONSUME, model="hidden-model")
        self.log(1, status.LOG_TYPE_ERROR, created=self.now - 90_000)

    def tearDown(self):
        self.conn.close()

    def log(self, channel, kind, group="default", model="test-model", content="", completion=10,
            frt=0, created=None):
        self.conn.execute('''
            INSERT INTO logs (model_name, "group", channel_id, type, created_at, quota,
                prompt_tokens, completion_tokens, use_time, is_stream, content, other)
            VALUES (?, ?, ?, ?, ?, 1, 10, ?, 10, 1, ?, ?)
        ''', (model, group, channel, kind, self.now - 100 if created is None else created,
              completion, content, json.dumps({"frt": frt})))

    def build(self):
        # build_statuses closes its connection; keep the in-memory fixture available for assertions.
        class ReadOnlyFixture:
            execute = self.conn.execute

            def close(self):
                pass

        with patch.object(status, "connect_ro", return_value=ReadOnlyFixture()), \
                patch.object(status, "now_ts", return_value=self.now):
            return status.build_statuses()

    def test_channel_totals_slots_and_group_isolation(self):
        models = self.build()
        self.assertEqual(len(models), 2, "the existing model hide threshold still applies")
        item = next(m for m in models if m["group"] == "default")
        self.assertEqual((item["total_requests"], item["success_count"], item["error_count"]), (5, 2, 3))
        channels = {c["channel_id"]: c for c in item["channels"]}
        self.assertEqual(set(channels), {1, 2, 3, 4, 99})
        self.assertEqual(channels[1]["success_rate"], 50)
        self.assertEqual((item["prompt_tokens"], item["completion_tokens"], item["total_tokens"]), (20, 400, 420))
        self.assertEqual(channels[2]["success_rate"], 100)
        self.assertEqual(channels[2]["total_requests"], 1, "small channel counts are not hidden")
        self.assertEqual(channels[3]["total_requests"], 0)
        self.assertEqual(channels[4]["channel_name"], "Off")
        self.assertEqual(channels[99]["channel_name"], "已删除渠道 #99")
        self.assertEqual(channels[1]["current_status"], "red")
        self.assertEqual(channels[2]["current_status"], "green")
        for field in ("total_requests", "success_count", "error_count", "quota", "prompt_tokens", "completion_tokens", "total_tokens"):
            self.assertEqual(sum(c[field] for c in item["channels"]), item[field], field)
        for index, slot in enumerate(item["slot_data"]):
            for field in ("total_requests", "success_count", "error_count"):
                self.assertEqual(sum(c["slot_data"][index][field] for c in item["channels"]), slot[field])
        vip = next(m for m in models if m["group"] == "vip")
        self.assertEqual(vip["total_requests"], 3)
        self.assertEqual(vip["channels"][0]["total_requests"], 3)
        self.assertEqual(channels[1]["recent_avg_first_response_time"], 1000)
        self.assertEqual(channels[2]["recent_avg_first_response_time"], 3000)
        self.assertEqual(
            {mapping["mapping_label"]: mapping["total_requests"] for mapping in item["mappings"]},
            {"test-model→upstream-test": 2, "直连": 3},
        )
        self.assertEqual(channels[1]["mappings"][0]["mapping_label"], "test-model→upstream-test")
        self.assertEqual(channels[1]["mappings"][0]["error_count"], 1)

    def test_recent_metrics_take_ten_per_channel(self):
        for i in range(12):
            self.log(1, status.LOG_TYPE_CONSUME, frt=2000, created=self.now - i)
        item = next(m for m in self.build() if m["group"] == "default")
        channels = {c["channel_id"]: c for c in item["channels"]}
        self.assertEqual(item["recent_avg_first_response_time"], 2000)
        self.assertEqual(channels[1]["recent_avg_first_response_time"], 2000)
        self.assertEqual(channels[2]["recent_avg_first_response_time"], 3000)


class StatusCacheTests(unittest.TestCase):
    def test_expired_snapshot_returns_while_one_background_refresh_runs(self):
        started = threading.Event()
        release = threading.Event()
        original_cache = dict(status.CACHE)
        original_building = status.CACHE["building"]

        class OptionsConnection:
            def close(self):
                pass

        def slow_build():
            started.set()
            release.wait(timeout=2)
            return [{"model_name": "fresh"}]

        key = "24h|30|95|80|2||"
        with status.CACHE_READY:
            status.CACHE.update(key=key, expires_at=time.time() - 1, data=[{"model_name": "stale"}], building=False)
        try:
            with patch.object(status, "connect_ro", return_value=OptionsConnection()), \
                    patch.object(status, "option_map", return_value={}), \
                    patch.object(status, "thresholds", return_value=(95, 80)), \
                    patch.object(status, "window_minutes", return_value=1440), \
                    patch.object(status, "slot_minutes", return_value=30), \
                    patch.object(status, "hide_threshold", return_value=2), \
                    patch.object(status, "refresh_seconds", return_value=1800), \
                    patch.object(status, "window_key_from_minutes", return_value="24h"), \
                    patch.object(status, "build_statuses", side_effect=slow_build):
                self.assertEqual(status.get_cached_statuses(), [{"model_name": "stale"}])
                self.assertTrue(started.wait(timeout=1), "background refresh did not start")
                release.set()
                deadline = time.monotonic() + 1
                with status.CACHE_READY:
                    while status.CACHE["building"] and time.monotonic() < deadline:
                        status.CACHE_READY.wait(timeout=0.05)
                self.assertEqual(status.CACHE["data"], [{"model_name": "fresh"}])
        finally:
            release.set()
            with status.CACHE_READY:
                status.CACHE.clear()
                status.CACHE.update(original_cache)
                status.CACHE["building"] = original_building
if __name__ == "__main__":
    unittest.main()
