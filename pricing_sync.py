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
import re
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


class NoModelMatch(SyncError):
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


def model_name_variants(name):
    """Prefer exact IDs, then remove only leading tags and namespace segments."""
    current = name.strip()
    variants = []
    while current:
        if current not in variants:
            variants.append(current)
        untagged = re.sub(r"^(?:\[[^\[\]]*\])+\s*", "", current).strip()
        if untagged != current:
            current = untagged
        elif "/" in current:
            current = current.split("/", 1)[1].strip()
        else:
            break
    return variants


def is_free_model(name):
    return name.strip().lower().endswith("-free")


def mapping_target(name, mapping):
    current, visited = name, {name}
    while mapping.get(current):
        target = mapping[current]
        if target == current:
            return current
        if target in visited:
            raise SyncError("channel model mapping contains a cycle")
        visited.add(target)
        current = target
    return current


def channel_routes(conn):
    routes = {}
    rows = conn.execute(
        "SELECT abilities.model, channels.id, channels.status, MAX(abilities.enabled), "
        "COALESCE(channels.priority, 0), channels.model_mapping "
        "FROM abilities JOIN channels ON channels.id = abilities.channel_id "
        "WHERE abilities.model IS NOT NULL AND abilities.model <> '' "
        "GROUP BY abilities.model, channels.id ORDER BY COALESCE(channels.priority, 0) DESC, channels.id")
    for name, channel_id, status, enabled, priority, raw in rows:
        route = {"channel_id": channel_id, "priority": priority,
                 "active": status == 1 and enabled == 1, "target": name}
        try:
            mapping = json.loads(raw) if raw else {}
            if mapping is None:
                mapping = {}
            if not isinstance(mapping, dict) or any(not isinstance(value, str) for value in mapping.values()):
                raise SyncError("invalid channel model mapping")
            route["target"] = mapping_target(name, mapping)
        except (ValueError, SyncError) as exc:
            route["error"] = str(exc) if isinstance(exc, SyncError) else "invalid channel model mapping JSON"
        routes.setdefault(name, []).append(route)
    for name, values in routes.items():
        active = [route for route in values if route["active"]]
        routes[name] = active or values
    return routes


def check_ratio_billing(entry):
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


def same_prices(left, right):
    return left.keys() == right.keys() and all(
        math.isclose(value, right[key], rel_tol=1e-10, abs_tol=1e-12) for key, value in left.items())


def catalog_price(name, index, qualified):
    for variant in model_name_variants(name):
        candidates = index.get(variant) or ([qualified[variant]] if variant in qualified else [])
        if not candidates:
            continue
        prices = token_prices(candidates[0][2])
        if any(not same_prices(prices, token_prices(candidate[2])) for candidate in candidates[1:]):
            raise SyncError("ambiguous provider prices")
        provider, source_model, _ = candidates[0]
        return {"source": provider + "/" + source_model, "matched_name": variant,
                "model_id": source_model, "prices": prices}
    raise NoModelMatch("no authoritative model match after removing leading tags/namespaces")


def target_price(name, original, index, qualified, references):
    variants = model_name_variants(name)
    # A redirected model with custom billing must not be converted to a flat alias price.
    if name != original and name in references:
        check_ratio_billing(references[name])
    try:
        result = catalog_price(name, index, qualified)
        if result["model_id"] != original and result["model_id"] in references:
            check_ratio_billing(references[result["model_id"]])
        return result
    except NoModelMatch:
        for variant in variants:
            if variant == original:
                continue
            target = references.get(variant)
            if not target or "ModelRatio" not in (target.get("configured") or {}):
                continue
            check_ratio_billing(target)
            configured = target["configured"]
            effective = target.get("effective") or {}
            prices = {"ModelRatio": number(configured["ModelRatio"], "configured target ModelRatio")}
            for key in ["CompletionRatio", "CacheRatio", "CreateCacheRatio"]:
                value = effective.get(key, configured.get(key))
                if value is not None:
                    prices[key] = number(value, "configured target " + key)
            if "CompletionRatio" not in prices:
                raise SyncError("redirect target has no reliable completion ratio")
            if not isinstance(target.get("version"), str) or not target["version"]:
                raise SyncError("redirect target is missing its pricing version")
            return {"source": "newapi/" + variant, "matched_name": variant, "prices": prices,
                    "reference": target}
        raise NoModelMatch("no models.dev price or explicitly configured target token price") from None


def make_plan(entries, catalog, config, routes=None, references=None):
    index, qualified = source_index(catalog, config.get("providers", PROVIDERS))
    aliases = config.get("aliases", {})
    excluded = set(config.get("exclude_models", []))
    routes = routes or {}
    references = references or {entry["model_name"]: entry for entry in entries}
    dependencies = {}
    changes, skipped, matched = [], [], []
    for entry in entries:
        name = entry["model_name"]
        details = []
        try:
            if name in excluded:
                raise SyncError("excluded by configuration")
            check_ratio_billing(entry)
            old = entry.get("configured") or {}
            selected_channel_id = None
            if is_free_model(name):
                resolution = {"source": "rule/-free", "matched_name": name,
                              "prices": {"ModelRatio": 0, "CompletionRatio": 0,
                                         "CacheRatio": 0, "CreateCacheRatio": 0}}
            elif name in aliases:
                if aliases[name] not in qualified:
                    raise SyncError("explicit alias target not found")
                candidate = qualified[aliases[name]]
                resolution = {"source": aliases[name], "matched_name": candidate[1],
                              "prices": token_prices(candidate[2])}
            else:
                resolution = None
                candidates = sorted(routes.get(name) or [{"target": name}],
                                    key=lambda route: (-(route.get("priority") or 0), route.get("channel_id", 0)))
                for route in candidates:
                    detail = {key: value for key, value in route.items() if key != "active"}
                    try:
                        if route.get("error"):
                            raise SyncError(route["error"])
                        if is_free_model(route["target"]):
                            raise SyncError("free redirect target excluded for non-free model")
                        candidate = target_price(route["target"], name, index, qualified, references)
                        detail.update({key: value for key, value in candidate.items() if key != "reference"})
                        detail["selected"] = resolution is None
                        if resolution is None:
                            resolution = candidate
                            selected_channel_id = route.get("channel_id")
                    except SyncError as exc:
                        detail["error"] = str(exc)
                    details.append(detail)
                if resolution is None:
                    if len(details) == 1:
                        raise SyncError(details[0]["error"])
                    raise SyncError("no channel target has a reliable non-free token price; model left unchanged")
            prices = resolution["prices"]
            draft = copy.deepcopy(old)
            draft.update(prices)
            changed = any(key not in old or not isinstance(old[key], (int, float))
                          or not math.isclose(old[key], value, rel_tol=1e-10, abs_tol=1e-12)
                          for key, value in prices.items())
            if changed:
                version = entry.get("version")
                if not isinstance(version, str) or not version:
                    raise SyncError("missing pricing version")
                changes.append({"model_name": name, "expected_version": version, "pricing": draft})
                dependencies[name] = [resolution["reference"]] if resolution.get("reference") else []
            match = {"model": name, "source": resolution["source"],
                     "prices": prices, "changed": changed, "targets": details}
            if selected_channel_id is not None:
                match["selected_channel_id"] = selected_channel_id
            matched.append(match)
        except SyncError as exc:
            skipped.append({"model": name, "reason": str(exc), "targets": details})
    # No-op version checks keep copied target prices consistent with the same atomic write.
    planned = {change["model_name"]: change for change in changes}
    deferred = {name for name, targets in dependencies.items() if any(
        target["model_name"] in planned and planned[target["model_name"]]["pricing"] != target["configured"]
        for target in targets)}
    if deferred:
        for item in matched:
            if item["model"] in deferred:
                skipped.append({"model": item["model"], "reason": "referenced target is repriced in this batch; alias deferred",
                                "targets": item["targets"]})
        changes = [change for change in changes if change["model_name"] not in deferred]
        matched = [item for item in matched if item["model"] not in deferred]
    changed_names = {change["model_name"] for change in changes}
    guards = {target["model_name"]: {"model_name": target["model_name"], "expected_version": target["version"],
              "pricing": target["configured"]} for name in changed_names for target in dependencies.get(name, [])}
    checks = [guard for name, guard in guards.items() if name not in changed_names]
    return {"changes": changes, "checks": checks, "matched": matched, "skipped": skipped}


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

    def routes(self):
        with closing(sqlite3.connect("file:" + self.db_path + "?mode=ro", uri=True, timeout=30)) as conn:
            return channel_routes(conn)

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
                names = self.models()
                routes = self.routes()
                reference_names = set(names)
                for name in names:
                    for route in routes.get(name, [{"target": name}]):
                        reference_names.update(model_name_variants(route["target"]))
                references = {entry["model_name"]: entry for entry in self.snapshot(config, sorted(reference_names))}
                entries = [references[name] for name in names]
                plan = make_plan(entries, catalog, config, routes, references)
                report.update({"models": len(entries), "matched": plan["matched"], "skipped": plan["skipped"],
                               "changed": len(plan["changes"]), "updated": 0})
                if apply and plan["changes"]:
                    backup_name = "pricing-before-" + datetime.now(SHANGHAI).strftime("%Y%m%d-%H%M%S-%f") + ".json"
                    json_write(self.state_dir / "backups" / backup_name,
                               {"entries": list(references.values()), "changes": plan["changes"], "checks": plan["checks"]})
                    report["backup"] = "backups/" + backup_name
                    self.api(config, "/api/option/model_pricing", "PATCH", {"changes": plan["changes"] + plan["checks"]})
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
