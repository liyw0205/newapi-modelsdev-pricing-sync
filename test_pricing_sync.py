import copy
from contextlib import closing
from datetime import datetime
import hashlib
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlparse

from configure_pricing_sync import configure
from pricing_sync import (PricingSync, SHANGHAI, SyncError, json_read, json_write,
                          channel_routes, make_plan, mapping_target, model_name_variants,
                          next_slot, schedule_slot, token_prices)
from model_status_server import refresh_seconds


def catalog(cost=None, output=None):
    return {"openai": {"models": {"test-model": {"id": "test-model",
            "cost": cost or {"input": 2, "output": 10, "cache_read": 0.2, "cache_write": 2.5},
            "modalities": {"output": output or ["text"]}}}}}


def entry(configured=None, name="test-model"):
    return {"model_name": name, "version": "test-version", "configured": configured or {}, "effective": {}}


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
        for name in ["test-model-latest", "test-model-1017", "test-model-free-preview"]:
            self.assertFalse(make_plan([entry(name=name)], catalog(), {})["changes"])

    def test_free_suffix_sets_all_token_prices_to_zero(self):
        for name in ["deepseek-v4.1-flash-1017-free", "deepseek/deepseek-v4.1-flash-1017-free",
                     "[ais][tag]unknown-free", "unknown-FREE"]:
            with self.subTest(name=name):
                current = entry({"ModelRatio": 37.5, "CompletionRatio": 4, "CacheRatio": 1,
                                 "CreateCacheRatio": 1.25, "AudioRatio": 2}, name)
                result = make_plan([current], catalog(), {})
                self.assertEqual(result["matched"][0]["source"], "rule/-free")
                self.assertEqual(result["changes"][0]["pricing"], {"ModelRatio": 0, "CompletionRatio": 0,
                                 "CacheRatio": 0, "CreateCacheRatio": 0, "AudioRatio": 2})
                current["configured"] = result["changes"][0]["pricing"]
                self.assertFalse(make_plan([current], catalog(), {})["changes"])

    def test_free_rule_wins_over_catalog_redirects_and_explicit_aliases(self):
        result = make_plan([entry(name="test-model-free")], catalog(),
                           {"aliases": {"test-model-free": "openai/test-model"}},
                           {"test-model-free": [{"target": "test-model"}]})
        self.assertEqual(result["changes"][0]["pricing"]["ModelRatio"], 0)

    def test_free_rule_preserves_exclusions_billing_protection_and_version_checks(self):
        current = entry(name="unknown-free")
        self.assertFalse(make_plan([current], catalog(), {"exclude_models": ["unknown-free"]})["changes"])
        for old in [{"ModelPrice": 1}, {"billing_setting.billing_mode": "tiered_expr"},
                    {"billing_setting.plugin_billing_expr": {"task": "1"}}]:
            self.assertFalse(make_plan([entry(old, "unknown-free")], catalog(), {})["changes"])
        current["plugin_variants"] = [{"plugin_key": "task"}]
        self.assertFalse(make_plan([current], catalog(), {})["changes"])
        current.pop("plugin_variants")
        current.pop("version")
        self.assertFalse(make_plan([current], catalog(), {})["changes"])

    def test_leading_tags_and_namespaces(self):
        for name in ["[ais][\U0001f95a]test-model", "provider/test-model", "org/provider/[tag]test-model",
                     "[tag]provider/[other]test-model"]:
            with self.subTest(name=name):
                result = make_plan([entry(name=name)], catalog(), {})
                self.assertEqual(result["changes"][0]["model_name"], name)
                self.assertEqual(result["matched"][0]["source"], "openai/test-model")
        self.assertEqual(model_name_variants("provider/test-model-free")[-1], "test-model-free")
        self.assertEqual(model_name_variants("test[tag]-model"), ["test[tag]-model"])

    def test_exact_model_id_wins_over_stripped_namespace(self):
        source = catalog()
        model = copy.deepcopy(source["openai"]["models"]["test-model"])
        model.update({"id": "provider/test-model", "cost": {"input": 6, "output": 12}})
        source["openai"]["models"]["provider/test-model"] = model
        result = make_plan([entry(name="provider/test-model")], source, {})
        self.assertEqual(result["changes"][0]["pricing"]["ModelRatio"], 3)

    def test_canonical_model_id_matches_qualified_bare_and_tagged_names(self):
        source = catalog()
        source["openai"]["models"]["test-model"]["canonical_model_id"] = "openai/release-1017"
        for name in ["release-1017", "openai/release-1017", "[ais]provider/release-1017"]:
            with self.subTest(name=name):
                result = make_plan([entry(name=name)], source, {})
                self.assertEqual(result["changes"][0]["pricing"]["ModelRatio"], 1)
                self.assertEqual(result["matched"][0]["source"], "openai/test-model")
                self.assertEqual(result["matched"][0]["targets"][0]["canonical_model_id"], "openai/release-1017")
        for name in ["release", "release-1018", "release-1017-latest"]:
            self.assertFalse(make_plan([entry(name=name)], source, {})["changes"])

    def test_auto_uses_single_successful_canonical_channel_without_existing_prices(self):
        source = catalog()
        source["openai"]["models"]["test-model"]["canonical_model_id"] = "openai/release-1017"
        target = entry({"ModelRatio": 0.02, "CompletionRatio": 4}, "release-1017")
        target.pop("version")
        routes = {"auto": [{"channel_id": 1, "priority": 20, "target": "unknown"},
                            {"channel_id": 2, "priority": 10, "target": "release-1017-free"},
                            {"channel_id": 3, "target": "release-1017"}]}
        result = make_plan([entry(name="auto")], source, {}, routes, {"release-1017": target})
        self.assertEqual(result["changes"][0]["pricing"]["ModelRatio"], 1)
        self.assertEqual(result["matched"][0]["selected_channel_id"], 3)
        self.assertEqual(result["matched"][0]["source"], "openai/test-model")
        self.assertFalse(result["skipped"])
        self.assertTrue(all(detail.get("error") for detail in result["matched"][0]["targets"][:2]))

    def test_exact_and_provider_qualified_ids_win_over_canonical_aliases(self):
        source = catalog()
        other = copy.deepcopy(source["openai"]["models"]["test-model"])
        other.update({"id": "other-model", "canonical_model_id": "openai/test-model",
                      "cost": {"input": 6, "output": 12}})
        source["openai"]["models"]["other-model"] = other
        for name in ["test-model", "openai/test-model"]:
            result = make_plan([entry(name=name)], source, {})
            self.assertEqual(result["changes"][0]["pricing"]["ModelRatio"], 1)
            self.assertEqual(result["matched"][0]["source"], "openai/test-model")

    def test_identical_canonical_alias_prices_use_stable_source_id(self):
        source = catalog()
        model = source["openai"]["models"]["test-model"]
        model["canonical_model_id"] = "openai/release-1017"
        other = copy.deepcopy(model)
        other["id"] = "another-model"
        source["openai"]["models"]["another-model"] = other
        result = make_plan([entry(name="release-1017")], source, {})
        self.assertEqual(result["changes"][0]["pricing"]["ModelRatio"], 1)
        self.assertEqual(result["matched"][0]["source"], "openai/another-model")

    def test_conflicting_canonical_prices_do_not_block_another_channel(self):
        source = catalog()
        model = source["openai"]["models"]["test-model"]
        model["canonical_model_id"] = "openai/release-1017"
        other = copy.deepcopy(model)
        other.update({"id": "other-model", "cost": {"input": 6, "output": 12}})
        source["openai"]["models"]["other-model"] = other
        self.assertFalse(make_plan([entry(name="release-1017")], source, {})["changes"])
        routes = {"auto": [{"channel_id": 1, "target": "release-1017"},
                            {"channel_id": 2, "target": "test-model"}]}
        result = make_plan([entry(name="auto")], source, {}, routes)
        self.assertEqual(result["matched"][0]["selected_channel_id"], 2)
        self.assertIn("ambiguous", result["matched"][0]["targets"][0]["error"])

    def test_canonical_metadata_cannot_claim_another_provider_namespace(self):
        for canonical in [None, True, [], {}, "", "relay/release-1017"]:
            source = catalog()
            source["openai"]["models"]["test-model"]["canonical_model_id"] = canonical
            with self.subTest(canonical=canonical):
                self.assertFalse(make_plan([entry(name="release-1017")], source, {})["changes"])

    def test_canonical_matching_preserves_target_billing_protection(self):
        source = catalog()
        source["openai"]["models"]["test-model"]["canonical_model_id"] = "openai/release-1017"
        for target in [entry({"ModelPrice": 0}, "release-1017"),
                       entry({"billing_setting.billing_mode": "tiered_expr"}, "test-model")]:
            result = make_plan([entry(name="auto")], source, {}, {"auto": [{"target": "release-1017"}]},
                               {target["model_name"]: target})
            self.assertFalse(result["changes"])

    def test_redirect_uses_actual_model_not_alias_catalog_price(self):
        current = entry(name="auto")
        source = catalog()
        source["openai"]["models"]["auto"] = {"id": "auto", "cost": {"input": 50, "output": 100}}
        result = make_plan([current], source, {}, {"auto": [{"channel_id": 1, "target": "[tag]test-model"}]})
        self.assertEqual(result["changes"][0]["model_name"], "auto")
        self.assertEqual(result["changes"][0]["pricing"]["ModelRatio"], 1)

    def test_redirect_never_inherits_explicit_newapi_prices(self):
        alias = entry(name="auto")
        target = entry({"ModelRatio": 0.02, "CompletionRatio": 4, "CacheRatio": 0.135}, "custom-real-model")
        result = make_plan([alias], catalog(), {}, {"auto": [{"channel_id": 1, "target": "custom-real-model"}]},
                           {"custom-real-model": target})
        self.assertFalse(result["changes"])
        self.assertFalse(result["matched"])
        self.assertIn("models.dev", result["skipped"][0]["reason"])

    def test_prefix_never_inherits_existing_canonical_price(self):
        alias = entry(name="provider/[tag]custom-real-model")
        target = entry({"ModelRatio": 0.03, "CompletionRatio": 3}, "custom-real-model")
        result = make_plan([alias], catalog(), {}, references={"custom-real-model": target})
        self.assertFalse(result["changes"])
        self.assertIn("models.dev", result["skipped"][0]["reason"])

    def test_unlisted_alias_target_is_skipped_even_when_target_is_repriced(self):
        alias = entry(name="auto")
        target = entry({"ModelRatio": 0.02, "CompletionRatio": 4}, "custom-real-model")
        routes = {"auto": [{"target": "custom-real-model"}], "custom-real-model": [{"target": "test-model"}]}
        result = make_plan([alias, target], catalog(), {}, routes)
        self.assertEqual([change["model_name"] for change in result["changes"]], ["custom-real-model"])
        self.assertEqual(result["skipped"][0]["model"], "auto")
        self.assertIn("models.dev", result["skipped"][0]["reason"])

    def test_redirect_never_copies_generic_self_use_default(self):
        alias = entry(name="auto")
        target = entry(name="custom-real-model")
        target["effective"] = {"ModelRatio": 37.5, "CompletionRatio": 1}
        result = make_plan([alias], catalog(), {}, {"auto": [{"target": "custom-real-model"}]},
                           {"custom-real-model": target})
        self.assertFalse(result["changes"])

    def test_redirect_targets_with_identical_prices_are_accepted(self):
        current = entry(name="auto")
        routes = {"auto": [{"channel_id": 1, "target": "test-model"},
                            {"channel_id": 2, "target": "[tag]test-model"}]}
        result = make_plan([current], catalog(), {}, routes)
        self.assertEqual(len(result["changes"]), 1)
        self.assertEqual(len(result["matched"][0]["targets"]), 2)

    def test_different_or_unresolved_redirect_targets_do_not_block_success(self):
        current = entry(name="auto")
        source = catalog()
        source["openai"]["models"]["expensive"] = {"id": "expensive", "cost": {"input": 5, "output": 10}}
        for second in ["expensive", "unknown", "auto"]:
            with self.subTest(second=second):
                result = make_plan([current], source, {}, {"auto": [{"target": "test-model"}, {"target": second}]})
                self.assertEqual(result["changes"][0]["pricing"]["ModelRatio"], 1)
                self.assertFalse(result["skipped"])
                self.assertEqual(len(result["matched"][0]["targets"]), 2)

    def test_first_success_is_chosen_by_priority_then_channel_id(self):
        source = catalog()
        source["openai"]["models"]["expensive"] = {"id": "expensive", "cost": {"input": 5, "output": 10}}
        routes = {"auto": [{"channel_id": 1, "priority": 0, "target": "test-model"},
                            {"channel_id": 3, "priority": 5, "target": "test-model"},
                            {"channel_id": 2, "priority": 5, "target": "expensive"},
                            {"channel_id": 4, "priority": 10, "target": "unknown"}]}
        result = make_plan([entry(name="auto")], source, {}, routes)
        self.assertEqual(result["changes"][0]["pricing"]["ModelRatio"], 2.5)
        match = result["matched"][0]
        self.assertEqual(match["selected_channel_id"], 2)
        self.assertEqual([detail["channel_id"] for detail in match["targets"]], [4, 2, 3, 1])
        self.assertEqual([detail["channel_id"] for detail in match["targets"] if detail.get("selected")], [2])

    def test_nonfree_alias_skips_free_target_even_with_explicit_zero_price(self):
        target = entry({"ModelRatio": 0, "CompletionRatio": 0}, "custom-free")
        routes = {"auto": [{"channel_id": 1, "priority": 10, "target": "provider/custom-free"},
                            {"channel_id": 2, "target": "test-model"}]}
        result = make_plan([entry(name="auto")], catalog(), {}, routes, {"custom-free": target})
        self.assertEqual(result["changes"][0]["pricing"]["ModelRatio"], 1)
        self.assertEqual(result["matched"][0]["selected_channel_id"], 2)
        self.assertIn("free redirect target", result["matched"][0]["targets"][0]["error"])

    def test_all_failed_free_or_unsupported_targets_leave_alias_unchanged(self):
        routes = {"auto": [{"target": "unknown"}, {"target": "custom-free"},
                            {"target": "broken", "error": "invalid channel model mapping"},
                            {"target": "test-model"}]}
        references = {"test-model": entry({"ModelPrice": 1})}
        result = make_plan([entry(name="auto")], catalog(), {}, routes, references)
        self.assertFalse(result["changes"])
        self.assertEqual(len(result["skipped"][0]["targets"]), 4)
        self.assertTrue(all(detail.get("error") for detail in result["skipped"][0]["targets"]))

    def test_configured_prices_never_override_official_target_prices(self):
        first = entry({"ModelRatio": 0.03, "CompletionRatio": 3}, "test-model")
        other = entry({"ModelRatio": 0.02, "CompletionRatio": 4}, "other-model")
        source = catalog()
        source["openai"]["models"]["other-model"] = {"id": "other-model", "cost": {"input": 5, "output": 10}}
        routes = {"auto": [{"channel_id": 2, "priority": 5, "target": "other-model"},
                            {"channel_id": 1, "target": "test-model"}]}
        result = make_plan([entry(name="auto")], source, {}, routes,
                           {"test-model": first, "other-model": other})
        self.assertEqual(result["changes"][0]["pricing"]["ModelRatio"], 2.5)
        self.assertEqual(result["matched"][0]["source"], "openai/other-model")

    def test_missing_official_target_skips_existing_price_and_tries_next_channel(self):
        custom = entry({"ModelRatio": 0.02, "CompletionRatio": 4}, "custom-model")
        routes = {"auto": [{"channel_id": 1, "priority": 10, "target": "custom-model"},
                            {"channel_id": 2, "target": "test-model"}]}
        result = make_plan([entry(name="auto")], catalog(), {}, routes, {"custom-model": custom})
        self.assertEqual(result["changes"][0]["pricing"]["ModelRatio"], 1)
        self.assertEqual(result["matched"][0]["selected_channel_id"], 2)
        self.assertIn("models.dev", result["matched"][0]["targets"][0]["error"])

    def test_catalog_target_does_not_require_configured_price_or_version(self):
        target = entry(name="test-model")
        target.pop("version")
        target["effective"] = {"ModelRatio": 37.5}
        result = make_plan([entry(name="auto")], catalog(), {}, {"auto": [{"target": "test-model"}]},
                           {"test-model": target})
        self.assertEqual(result["changes"][0]["pricing"]["ModelRatio"], 1)

    def test_alias_and_target_get_official_prices_in_same_batch(self):
        alias = entry(name="auto")
        target = entry({"ModelRatio": 0.02, "CompletionRatio": 4})
        result = make_plan([alias, target], catalog(), {}, {"auto": [{"target": "test-model"}]})
        self.assertEqual([change["model_name"] for change in result["changes"]], ["auto", "test-model"])
        self.assertTrue(all(change["pricing"]["ModelRatio"] == 1 for change in result["changes"]))
        self.assertFalse(result["skipped"])

    def test_unselected_target_repricing_does_not_defer_alias(self):
        alias = entry(name="auto")
        other = entry({"ModelRatio": 0.02, "CompletionRatio": 4}, "custom-other")
        routes = {"auto": [{"channel_id": 1, "target": "test-model"},
                            {"channel_id": 2, "target": "custom-other"}],
                  "custom-other": [{"target": "test-model"}]}
        result = make_plan([alias, other], catalog(), {}, routes)
        self.assertEqual([change["model_name"] for change in result["changes"]], ["auto", "custom-other"])
        self.assertFalse(result["skipped"])

    def test_explicit_override_can_resolve_cross_channel_conflicts(self):
        result = make_plan([entry(name="auto")], catalog(), {"aliases": {"auto": "openai/test-model"}},
                           {"auto": [{"target": "unknown"}]})
        self.assertEqual(len(result["changes"]), 1)

    def test_redirect_target_custom_billing_and_tiered_source_stay_untouched(self):
        for name in ["test-model", "[tag]test-model"]:
            result = make_plan([entry(name="auto")], catalog(), {}, {"auto": [{"target": name}]},
                               {"test-model": entry({"ModelPrice": 0}, "test-model")})
            self.assertFalse(result["changes"])
        tiered = catalog({"input": 2, "output": 10, "tiers": [{"input": 4}]})
        result = make_plan([entry(name="auto")], tiered, {}, {"auto": [{"target": "test-model"}]},
                           {"test-model": entry({"ModelRatio": 1, "CompletionRatio": 5})})
        self.assertFalse(result["changes"])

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
            conn.execute("CREATE TABLE abilities (model TEXT, channel_id INTEGER, enabled INTEGER)")
            conn.execute("CREATE TABLE channels (id INTEGER, status INTEGER, model_mapping TEXT, priority INTEGER DEFAULT 0)")
            conn.execute("INSERT INTO abilities VALUES ('test-model', 1, 1)")
            conn.execute("INSERT INTO channels (id, status, model_mapping) VALUES (1, 1, '{}')")
        self.saved = entry({"AudioRatio": 3})
        self.entries = {"test-model": self.saved}
        self.source = catalog()
        self.patch_changes = []
        self.patches = 0
        self.conflict = False
        self.bad_snapshot = False
        self.source_failure = False
        self.gzip_source = False
        self.truncate_source = False
        self.mutate_target = False
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path == "/catalog":
                    payload = owner.source
                    status = 503 if owner.source_failure else 200
                else:
                    if self.headers.get("Authorization") != "Bearer test-token":
                        self.send_error(401)
                        return
                    names = parse_qs(urlparse(self.path).query).get("model", [])
                    rows = [owner.entries.get(name, entry(name=name)) for name in names]
                    payload = {"success": True, "data": {"entries": [] if owner.bad_snapshot else rows}}
                    status = 200
                body = json.dumps(payload).encode()
                compressed = self.path == "/catalog" and owner.gzip_source
                if compressed:
                    body = gzip.compress(body)
                    if owner.truncate_source:
                        body = body[:-4]
                self.send_response(status)
                if compressed:
                    self.send_header("Content-Encoding", "gzip")
                self.end_headers()
                self.wfile.write(body)

            def do_PATCH(self):
                owner.patches += 1
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.patch_changes = payload["changes"]
                if owner.mutate_target:
                    owner.entries["official-real-model"]["version"] = "concurrently-changed"
                    owner.entries["official-real-model"]["configured"]["ModelRatio"] = 7
                if owner.conflict or any(change["expected_version"] != owner.entries[change["model_name"]]["version"]
                                         for change in payload["changes"]):
                    self.send_response(409)
                    self.end_headers()
                    return
                for change in payload["changes"]:
                    owner.entries[change["model_name"]]["configured"] = change["pricing"]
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

    def test_gzip_catalog_is_decoded_and_synced_idempotently(self):
        self.gzip_source = True
        self.assertEqual(self.syncer.run(apply=True)["updated"], 1)
        self.assertEqual(self.saved["configured"]["ModelRatio"], 1)
        self.assertEqual(self.syncer.run(apply=True)["updated"], 0)
        self.assertEqual(self.patches, 1)

    def test_truncated_and_oversized_gzip_catalog_never_patch(self):
        self.gzip_source = True
        self.truncate_source = True
        with self.assertRaisesRegex(SyncError, "EOFError"):
            self.syncer.run(apply=True)
        self.truncate_source = False
        self.source["padding"] = "x" * (16 * 1024 * 1024 + 1)
        with self.assertRaisesRegex(SyncError, "exceeds 16 MiB"):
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

    def redirected_alias(self, target="official-real-model"):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE channels SET model_mapping = ?", (json.dumps({"test-model": target}),))
        self.entries[target] = entry({"ModelRatio": 0.02, "CompletionRatio": 4}, target)
        if target == "official-real-model":
            model = copy.deepcopy(self.source["openai"]["models"]["test-model"])
            model["id"] = target
            self.source["openai"]["models"][target] = model

    def test_redirect_target_not_in_abilities_gets_catalog_price_not_existing_price(self):
        self.redirected_alias()
        result = self.syncer.run(apply=True)
        self.assertEqual(result["updated"], 1)
        self.assertEqual(self.saved["configured"]["ModelRatio"], 1)
        self.assertEqual(result["models"], 1)
        self.assertEqual(result["matched"][0]["source"], "openai/official-real-model")
        self.assertEqual([change["model_name"] for change in self.patch_changes], ["test-model"])
        self.assertEqual(self.entries["official-real-model"]["configured"]["ModelRatio"], 0.02)

    def test_single_canonical_channel_is_synced_and_verified_idempotently(self):
        self.redirected_alias()
        self.source["openai"]["models"]["official-real-model"]["canonical_model_id"] = "openai/release-1017"
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE channels SET model_mapping = ?", (json.dumps({"test-model": "release-1017"}),))
            conn.execute("INSERT INTO channels VALUES (2, 1, ?, 10)", (json.dumps({"test-model": "unknown"}),))
            conn.execute("INSERT INTO abilities VALUES ('test-model', 2, 1)")
        self.entries["release-1017"] = entry({"ModelRatio": 7}, "release-1017")
        self.assertEqual(self.syncer.run()["changed"], 1)
        self.assertEqual(self.patches, 0)
        result = self.syncer.run(apply=True)
        self.assertEqual(result["updated"], 1)
        self.assertEqual(self.saved["configured"]["ModelRatio"], 1)
        self.assertEqual(result["matched"][0]["source"], "openai/official-real-model")
        self.assertEqual(result["matched"][0]["selected_channel_id"], 1)
        self.assertEqual(self.entries["release-1017"]["configured"]["ModelRatio"], 7)
        self.assertEqual(self.syncer.run(apply=True)["updated"], 0)
        self.assertEqual(self.patches, 1)

    def test_missing_catalog_target_never_copies_existing_price_or_writes(self):
        self.redirected_alias("custom-real-model")
        old = copy.deepcopy(self.saved)
        result = self.syncer.run(apply=True)
        self.assertEqual(result["updated"], 0)
        self.assertEqual(self.patches, 0)
        self.assertEqual(self.saved, old)
        self.assertIn("models.dev", result["skipped"][0]["reason"])

    def test_cross_channel_success_and_free_prices_are_written_idempotently(self):
        self.redirected_alias()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executemany("INSERT INTO channels VALUES (?, ?, ?, ?)",
                             [(2, 1, '{"test-model":"provider/custom-free"}', 10),
                              (3, 1, '{"test-model":"unknown"}', 20)])
            conn.executemany("INSERT INTO abilities VALUES (?, ?, ?)",
                             [("test-model", 2, 1), ("test-model", 3, 1), ("provider/custom-free", 2, 1)])
        free = entry({"ModelRatio": 37.5}, "provider/custom-free")
        self.entries[free["model_name"]] = free
        self.assertEqual(self.syncer.run()["changed"], 2)
        self.assertEqual(self.patches, 0)
        result = self.syncer.run(apply=True)
        self.assertEqual(result["updated"], 2)
        self.assertEqual(self.saved["configured"]["ModelRatio"], 1)
        self.assertEqual(free["configured"]["ModelRatio"], 0)
        self.assertEqual(next(item for item in result["matched"] if item["model"] == "test-model")["selected_channel_id"], 1)
        self.assertEqual(self.syncer.run(apply=True)["updated"], 0)
        self.assertEqual(self.patches, 1)
        self.assertEqual({change["model_name"] for change in self.patch_changes}, {"test-model", "provider/custom-free"})

    def test_concurrent_target_price_edit_neither_overrides_nor_blocks_catalog_price(self):
        self.redirected_alias()
        self.mutate_target = True
        self.assertEqual(self.syncer.run(apply=True)["updated"], 1)
        self.assertEqual(self.saved["configured"]["ModelRatio"], 1)
        self.assertEqual(self.entries["official-real-model"]["configured"]["ModelRatio"], 7)


class RouteTests(unittest.TestCase):
    def test_chain_self_mapping_and_cycle(self):
        self.assertEqual(mapping_target("auto", {"auto": "middle", "middle": "real", "real": "real"}), "real")
        self.assertEqual(mapping_target("real", {"real": "real"}), "real")
        self.assertEqual(mapping_target("auto", {"auto": ""}), "auto")
        with self.assertRaisesRegex(SyncError, "cycle"):
            mapping_target("auto", {"auto": "middle", "middle": "auto"})

    def test_only_serving_channels_and_active_routes_are_used(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("CREATE TABLE abilities (model TEXT, channel_id INTEGER, enabled INTEGER)")
            conn.execute("CREATE TABLE channels (id INTEGER, status INTEGER, model_mapping TEXT, priority INTEGER DEFAULT 0)")
            conn.executemany("INSERT INTO channels (id, status, model_mapping) VALUES (?, ?, ?)", [(1, 1, '{"auto":"real"}'),
                (2, 2, '{"auto":"wrong-disabled"}'), (3, 1, '{"auto":"irrelevant"}'),
                (4, 2, '{"future":"future-real"}'), (5, 1, 'broken json')])
            conn.executemany("INSERT INTO abilities VALUES (?, ?, ?)", [("auto", 1, 0), ("auto", 1, 1),
                ("auto", 2, 0), ("different-model", 3, 1), ("future", 4, 0), ("invalid", 5, 1)])
            routes = channel_routes(conn)
            self.assertEqual([route["target"] for route in routes["auto"]], ["real"])
            self.assertEqual(routes["different-model"][0]["target"], "different-model")
            self.assertEqual(routes["future"][0]["target"], "future-real")
            self.assertIn("error", routes["invalid"][0])

    def test_channel_priority_and_id_give_stable_order(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("CREATE TABLE abilities (model TEXT, channel_id INTEGER, enabled INTEGER)")
            conn.execute("CREATE TABLE channels (id INTEGER, status INTEGER, model_mapping TEXT, priority INTEGER)")
            conn.executemany("INSERT INTO channels VALUES (?, 1, '{}', ?)", [(1, None), (3, 5), (2, 5), (4, 10)])
            conn.executemany("INSERT INTO abilities VALUES ('auto', ?, 1)", [(3,), (1,), (4,), (2,)])
            routes = channel_routes(conn)["auto"]
            self.assertEqual([route["channel_id"] for route in routes], [4, 2, 3, 1])
            self.assertEqual([route["priority"] for route in routes], [10, 5, 5, 0])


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
