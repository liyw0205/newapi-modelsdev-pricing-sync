#!/usr/bin/env python3
"""Daily models.dev text-token prices, saved through New API's versioned API."""

from __future__ import annotations

import argparse
import copy
from contextlib import closing
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

SHANGHAI = timezone(timedelta(hours=8), "Asia/Shanghai")
PROVIDERS = ["openai", "anthropic", "google", "deepseek", "xai", "mistral",
             "cohere", "alibaba", "minimax", "moonshotai", "zai"]
LOG = logging.getLogger("pricing-sync")


class SyncError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def json_read(path, default=None):
    try:
        with open(path, encoding="utf-8") as stream:
            return json.load(stream)
    except FileNotFoundError:
        return default


def json_write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".pricing-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def schedule_slot(now):
    local = now.astimezone(SHANGHAI)
    slot = local.replace(hour=4, minute=0, second=0, microsecond=0)
    return slot if local >= slot else slot - timedelta(days=1)


def next_slot(now):
    return schedule_slot(now) + timedelta(days=1)


def number(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SyncError("missing or invalid " + field)
    if not math.isfinite(value) or value < 0:
        raise SyncError("negative or non-finite " + field)
    return float(value)


def token_prices(model):
    cost = model.get("cost")
    if not isinstance(cost, dict):
        raise SyncError("no token price")
    if any(isinstance(value, (dict, list)) and value for value in cost.values()):
        raise SyncError("tiered source price (left unchanged)")
    output_modalities = model.get("modalities", {}).get("output", ["text"])
    if output_modalities != ["text"]:
        raise SyncError("non-text output price")
    incoming = number(cost.get("input"), "input cost")
    outgoing = number(cost.get("output"), "output cost")
    if incoming == 0:
        raise SyncError("zero input cost (left unchanged)")
    if "reasoning" in cost and number(cost["reasoning"], "reasoning cost") != outgoing:
        raise SyncError("separate reasoning price")
    prices = {"ModelRatio": incoming / 2.0, "CompletionRatio": outgoing / incoming}
    for field, key in [("cache_read", "CacheRatio"), ("cache_write", "CreateCacheRatio")]:
        if field in cost:
            prices[key] = number(cost[field], field) / incoming
    return prices


def source_index(catalog, providers):
    if not isinstance(catalog, dict) or not catalog:
        raise SyncError("models.dev returned an empty or invalid catalog")
    index = {}
    qualified = {}
    for provider in providers:
        models = catalog.get(provider, {}).get("models", {})
        if not isinstance(models, dict):
            raise SyncError("invalid provider model catalog")
        for key, model in models.items():
            if not isinstance(model, dict) or model.get("id", key) != key:
                continue
            candidate = (provider, key, model)
            index.setdefault(key, []).append(candidate)
            qualified[provider + "/" + key] = candidate
    if not qualified:
        raise SyncError("no configured providers found in models.dev")
    return index, qualified


def make_plan(entries, catalog, config):
    index, qualified = source_index(catalog, config.get("providers", PROVIDERS))
    aliases = config.get("aliases", {})
    excluded = set(config.get("exclude_models", []))
    changes, skipped, matched = [], [], []
    for entry in entries:
        name = entry["model_name"]
        try:
            if name in excluded:
                raise SyncError("excluded by configuration")
            old = entry.get("configured") or {}
            effective = entry.get("effective") or {}
            if not isinstance(old, dict) or not isinstance(effective, dict):
                raise SyncError("invalid existing pricing")
            for values in (old, effective):
                if ("ModelPrice" in values or "billing_setting.billing_expr" in values
                        or values.get("billing_setting.billing_mode", "ratio") != "ratio"
                        or values.get("billing_setting.plugin_billing_expr")):
                    raise SyncError("per-call or expression billing (left unchanged)")
            if entry.get("plugin_variants") or entry.get("usage_schema"):
                raise SyncError("task plugin pricing (left unchanged)")
            if name in aliases:
                if aliases[name] not in qualified:
                    raise SyncError("explicit alias target not found")
                candidates = [qualified[aliases[name]]]
            else:
                candidates = index.get(name, [])
            if not candidates:
                raise SyncError("no exact authoritative model match")
            candidates_with_prices = [(candidate, token_prices(candidate[2])) for candidate in candidates]
            prices = candidates_with_prices[0][1]
            if any(value != prices for _, value in candidates_with_prices[1:]):
                raise SyncError("ambiguous provider prices")
            draft = copy.deepcopy(old)
            draft.update(prices)
            changed = any(key not in old or not isinstance(old[key], (int, float))
                          or not math.isclose(old[key], value, rel_tol=1e-10, abs_tol=1e-12)
                          for key, value in prices.items())
            provider, source_model, _ = candidates[0]
            matched.append({"model": name, "source": provider + "/" + source_model,
                            "prices": prices, "changed": changed})
            if changed:
                version = entry.get("version")
                if not isinstance(version, str) or not version:
                    raise SyncError("missing pricing version")
                changes.append({"model_name": name, "expected_version": version, "pricing": draft})
        except SyncError as exc:
            skipped.append({"model": name, "reason": str(exc)})
    return {"changes": changes, "matched": matched, "skipped": skipped}


class PricingSync:
    def __init__(self, config_path=None, state_dir=None, db_path=None):
        self.config_path = config_path or os.environ.get("PRICING_SYNC_CONFIG", "/app/pricing_config.json")
        self.state_dir = Path(state_dir or os.environ.get("PRICING_SYNC_STATE", "/state"))
        self.db_path = db_path or os.environ.get("DB_PATH", "/data/one-api.db")
        self.stop = threading.Event()
        self.next_run = None

    def config(self):
        value = json_read(self.config_path)
        if not isinstance(value, dict):
            raise SyncError("pricing configuration is missing")
        parsed = urlparse(value.get("api_base", ""))
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
            raise SyncError("invalid admin API base URL")
        if not value.get("admin_token") or not isinstance(value.get("admin_user_id"), int):
            raise SyncError("admin access token is not configured")
        return value

    def request(self, url, method="GET", data=None, headers=None):
        request = Request(url, method=method, headers={"User-Agent": "Mozilla/5.0 newapi-pricing-sync/1.0",
                          "Accept": "application/json", **(headers or {})},
                          data=None if data is None else json.dumps(data, allow_nan=False).encode())
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with build_opener(NoRedirect).open(request, timeout=60) as response:
                body = response.read(16 * 1024 * 1024 + 1)
                if len(body) > 16 * 1024 * 1024:
                    raise SyncError("JSON response exceeds 16 MiB")
                return json.loads(body)
        except HTTPError as exc:
            if exc.code == 409:
                raise SyncError("HTTP 409: pricing changed concurrently; no overwrite") from None
            raise SyncError("upstream HTTP " + str(exc.code)) from None
        except (ValueError, OSError) as exc:
            raise SyncError("request failed: " + type(exc).__name__) from None

    def api(self, config, path, method="GET", data=None):
        result = self.request(config["api_base"].rstrip("/") + path, method, data,
                              {"Authorization": "Bearer " + config["admin_token"],
                               "New-Api-User": str(config["admin_user_id"])})
        if not isinstance(result, dict) or result.get("success") is not True:
            raise SyncError("admin API rejected " + method + " " + path.split("?")[0])
        return result.get("data")

    def models(self):
        with closing(sqlite3.connect("file:" + self.db_path + "?mode=ro", uri=True, timeout=30)) as conn:
            return [row[0] for row in conn.execute(
                "SELECT DISTINCT model FROM abilities WHERE model IS NOT NULL AND model <> '' ORDER BY model")]

    def snapshot(self, config, names):
        entries = []
        for offset in range(0, len(names), 40):
            batch = names[offset:offset + 40]
            data = self.api(config, "/api/option/model_pricing?" + urlencode([("model", name) for name in batch]))
            if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
                raise SyncError("invalid pricing snapshot")
            returned = data["entries"]
            if sorted(entry["model_name"] for entry in returned) != sorted(batch):
                raise SyncError("pricing snapshot does not match requested models")
            entries.extend(returned)
        return entries

    def run(self, apply=False):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with open(self.state_dir / "sync.lock", "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SyncError("another pricing sync is running") from None
            previous = json_read(self.state_dir / "last_run.json", {}) or {}
            report = {"started_at": datetime.now(SHANGHAI).isoformat(), "mode": "apply" if apply else "preview",
                      "last_success_slot": previous.get("last_success_slot")}
            try:
                config = self.config()
                if not config.get("enabled", False) and apply:
                    raise SyncError("pricing sync is disabled")
                catalog = self.request(config.get("source_url", "https://models.dev/api.json"))
                entries = self.snapshot(config, self.models())
                plan = make_plan(entries, catalog, config)
                report.update({"models": len(entries), "matched": plan["matched"], "skipped": plan["skipped"],
                               "changed": len(plan["changes"]), "updated": 0})
                if apply and plan["changes"]:
                    backup_name = "pricing-before-" + datetime.now(SHANGHAI).strftime("%Y%m%d-%H%M%S-%f") + ".json"
                    json_write(self.state_dir / "backups" / backup_name, {"entries": entries, "changes": plan["changes"]})
                    report["backup"] = "backups/" + backup_name
                    self.api(config, "/api/option/model_pricing", "PATCH", {"changes": plan["changes"]})
                    report["updated"] = len(plan["changes"])
                    saved = {entry["model_name"]: entry for entry in
                             self.snapshot(config, [change["model_name"] for change in plan["changes"]])}
                    if any(saved[change["model_name"]]["configured"] != change["pricing"] for change in plan["changes"]):
                        raise SyncError("saved pricing verification failed; check backup before retrying")
                report["status"] = "success"
                if apply:
                    report["last_success_slot"] = schedule_slot(datetime.now(SHANGHAI)).date().isoformat()
                return report
            except Exception as exc:
                report.update({"status": "error", "error": str(exc) if isinstance(exc, SyncError) else type(exc).__name__})
                raise SyncError(report["error"]) from None
            finally:
                report["finished_at"] = datetime.now(SHANGHAI).isoformat()
                json_write(self.state_dir / ("last_run.json" if apply else "last_preview.json"), report)

    def scheduler(self):
        retries = 0
        self.next_run = next_slot(datetime.now(SHANGHAI))
        previous = json_read(self.state_dir / "last_run.json", {}) or {}
        last = previous.get("last_success_slot")
        if last and last < schedule_slot(datetime.now(SHANGHAI)).date().isoformat():
            self.next_run = datetime.now(SHANGHAI)
        LOG.info("daily schedule 04:00 Asia/Shanghai; next=%s", self.next_run.isoformat())
        while not self.stop.is_set():
            now = datetime.now(SHANGHAI)
            if now >= self.next_run:
                try:
                    if not self.config().get("enabled", False):
                        self.next_run = next_slot(now)
                        continue
                    result = self.run(apply=True)
                    LOG.info("sync success: updated=%s matched=%s skipped=%s", result["updated"],
                             len(result["matched"]), len(result["skipped"]))
                    retries = 0
                    self.next_run = next_slot(datetime.now(SHANGHAI))
                except Exception as exc:
                    retries += 1
                    delay = min(3600, 300 * 2 ** min(retries - 1, 4))
                    self.next_run = datetime.now(SHANGHAI) + timedelta(seconds=delay)
                    LOG.error("sync failed (%s); retry in %ss", str(exc) if isinstance(exc, SyncError)
                              else type(exc).__name__, delay)
            self.stop.wait(max(1, min(60, (self.next_run - datetime.now(SHANGHAI)).total_seconds())))

    def start(self):
        self.config()
        threading.Thread(target=self.scheduler, name="pricing-sync", daemon=True).start()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["preview", "sync", "status"])
    args = parser.parse_args()
    syncer = PricingSync()
    try:
        if args.command == "status":
            config = syncer.config()
            report = {"enabled": config.get("enabled", False), "schedule": "04:00 Asia/Shanghai",
                      "source": config.get("source_url", "https://models.dev/api.json"),
                      "next_daily_run": next_slot(datetime.now(SHANGHAI)).isoformat(),
                      "last_run": json_read(syncer.state_dir / "last_run.json"),
                      "last_preview": json_read(syncer.state_dir / "last_preview.json")}
        else:
            report = syncer.run(apply=args.command == "sync")
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    except SyncError as exc:
        parser.exit(1, "pricing-sync: " + str(exc) + "\n")


if __name__ == "__main__":
    main()
