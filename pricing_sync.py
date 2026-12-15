#!/usr/bin/env python3
"""Daily models.dev text-token prices, saved through New API's versioned API."""

from __future__ import annotations

import argparse
import copy
from contextlib import closing
import fcntl
import gzip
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
BILLING_MODE = "billing_setting.billing_mode"
BILLING_EXPR = "billing_setting.billing_expr"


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


def cost_values(cost):
    if not isinstance(cost, dict):
        raise SyncError("no token price")
    if any(isinstance(value, (dict, list)) and value for value in cost.values()):
        raise SyncError("unsupported nested source price")
    incoming = number(cost.get("input"), "input cost")
    outgoing = number(cost.get("output"), "output cost")
    if incoming == 0:
        raise SyncError("zero input cost (left unchanged)")
    if "reasoning" in cost and number(cost["reasoning"], "reasoning cost") != outgoing:
        raise SyncError("separate reasoning price")
    values = {"input": incoming, "output": outgoing}
    for field in ("cache_read", "cache_write"):
        if field in cost:
            values[field] = number(cost[field], field)
    return values


def context_prices(cost):
    raw_tiers = cost.get("tiers", [])
    if not isinstance(raw_tiers, list):
        raise SyncError("invalid context price tiers")
    if not raw_tiers and cost.get("context_over_200k"):
        legacy = cost["context_over_200k"]
        if not isinstance(legacy, dict):
            raise SyncError("invalid legacy context price")
        raw_tiers = [{**legacy, "tier": {"type": "context", "size": 200000}}]
    tiers, sizes = [], set()
    for raw in raw_tiers:
        if not isinstance(raw, dict) or not isinstance(raw.get("tier"), dict):
            raise SyncError("missing context tier threshold")
        tier = raw["tier"]
        size = tier.get("size")
        if (tier.get("type", "context") != "context" or isinstance(size, bool)
                or not isinstance(size, int) or size < 0 or size > 2**53 - 1 or size in sizes):
            raise SyncError("invalid or duplicate context tier threshold")
        sizes.add(size)
        tiers.append((size, {key: value for key, value in raw.items() if key != "tier"}))
    return sorted(tiers)


def token_prices(model):
    cost = model.get("cost")
    if not isinstance(cost, dict):
        raise SyncError("no token price")
    output_modalities = model.get("modalities", {}).get("output", ["text"])
    if output_modalities != ["text"]:
        raise SyncError("non-text output price")
    tiers = context_prices(cost)
    base = {key: value for key, value in cost.items() if key not in {"tiers", "context_over_200k"}}
    values = cost_values(base)
    incoming, outgoing = values["input"], values["output"]
    prices = {"ModelRatio": incoming / 2.0, "CompletionRatio": outgoing / incoming}
    for field, key in [("cache_read", "CacheRatio"), ("cache_write", "CreateCacheRatio")]:
        if field in values:
            prices[key] = values[field] / incoming
    if tiers:
        levels = [(None, base, values)] + [(size, raw, cost_values(raw)) for size, raw in tiers]
        if any("input_audio" in raw or "output_audio" in raw for _, raw, _ in levels):
            raise SyncError("separate audio price in context tiers")
        cache_fields = [field for field in ("cache_read", "cache_write")
                        if any(field in level for _, _, level in levels)]
        terms = [("p", "input"), ("c", "output")]
        terms.extend((var, field) for var, field in [("cr", "cache_read"), ("cc", "cache_write")]
                     if field in cache_fields)
        branches = []
        for size, _, level in levels:
            # Referenced cache variables are excluded from p in every branch.
            # Without an explicit cache price, bill those tokens as ordinary input.
            total = " + ".join(var + " * " + repr(level.get(field, level["input"])) for var, field in terms)
            label = "standard" if size is None else "context_over_" + str(size)
            branches.append("tier(" + json.dumps(label) + ", " + total + ")")
        expression = branches[-1]
        for position in reversed(range(len(tiers))):
            expression = "len <= " + str(tiers[position][0]) + " ? " + branches[position] + " : (" + expression + ")"
        prices.update({BILLING_MODE: "tiered_expr", BILLING_EXPR: "v1:" + expression})
    return prices


def source_index(catalog, providers):
    if not isinstance(catalog, dict) or not catalog:
        raise SyncError("models.dev returned an empty or invalid catalog")
    index = {}
    qualified = {}
    canonical_index = {}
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
            canonical = model.get("canonical_model_id")
            if isinstance(canonical, str) and canonical.startswith(provider + "/"):
                for variant in model_name_variants(canonical):
                    canonical_index.setdefault(variant, []).append(candidate)
    if not qualified:
        raise SyncError("no configured providers found in models.dev")
    for candidates in canonical_index.values():
        candidates.sort(key=lambda candidate: candidate[:2])
    return index, qualified, canonical_index


def normalize_model_name(name):
    return re.sub(r"\s+", "-", name.strip()).lower()


def model_name_variants(name):
    """Prefer full IDs, allowing lowercase/hyphens before stripping prefixes."""
    current = name.strip()
    variants = []
    while current:
        for variant in (current, normalize_model_name(current)):
            if variant not in variants:
                variants.append(variant)
        untagged = re.sub(r"^(?:\[[^\[\]]*\])+\s*", "", current).strip()
        if untagged != current:
            current = untagged
        elif "/" in current:
            current = current.split("/", 1)[1].strip()
        else:
            break
    return variants


def is_free_model(name):
    return normalize_model_name(name).endswith("-free")


def free_base_model(name):
    return re.sub(r"(?:-|\s+)free$", "", name.strip(), flags=re.IGNORECASE)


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


def check_ratio_billing(entry, managed_expressions=None):
    old = entry.get("configured") or {}
    effective = entry.get("effective") or {}
    if not isinstance(old, dict) or not isinstance(effective, dict):
        raise SyncError("invalid existing pricing")
    owned = (managed_expressions or {}).get(entry["model_name"], [])
    managed = (old.get(BILLING_MODE) == "tiered_expr" and old.get(BILLING_EXPR) in owned)
    for values in (old, effective):
        expression_billing = (BILLING_EXPR in values or values.get(BILLING_MODE, "ratio") != "ratio")
        managed_values = (managed and values.get(BILLING_MODE) == "tiered_expr"
                          and values.get(BILLING_EXPR) == old.get(BILLING_EXPR))
        if ("ModelPrice" in values or (expression_billing and not managed_values)
                or values.get("billing_setting.plugin_billing_expr")):
            raise SyncError("per-call or expression billing (left unchanged)")
    if entry.get("plugin_variants") or entry.get("usage_schema"):
        raise SyncError("task plugin pricing (left unchanged)")


def same_value(left, right):
    if (isinstance(left, (int, float)) and not isinstance(left, bool)
            and isinstance(right, (int, float)) and not isinstance(right, bool)):
        return math.isclose(left, right, rel_tol=1e-10, abs_tol=1e-12)
    return type(left) is type(right) and left == right


def same_prices(left, right):
    return left.keys() == right.keys() and all(same_value(value, right[key]) for key, value in left.items())


def catalog_price(name, index, qualified, canonical_index):
    for variant in model_name_variants(name):
        candidates = (index.get(variant) or ([qualified[variant]] if variant in qualified else [])
                      or canonical_index.get(variant, []))
        if not candidates:
            continue
        prices = token_prices(candidates[0][2])
        if any(not same_prices(prices, token_prices(candidate[2])) for candidate in candidates[1:]):
            raise SyncError("ambiguous models.dev prices")
        provider, source_model, _ = candidates[0]
        result = {"source": provider + "/" + source_model, "matched_name": variant,
                  "model_id": source_model, "prices": prices}
        canonical = candidates[0][2].get("canonical_model_id")
        if isinstance(canonical, str) and canonical:
            result["canonical_model_id"] = canonical
        return result
    raise NoModelMatch("no models.dev model match after normalizing spaces/case and removing leading tags/namespaces")


def target_price(name, original, index, qualified, canonical_index, references,
                 free_fallback=False, managed_expressions=None):
    # Preserve custom billing on redirected models; allow our own managed tiers.
    lookup_name = free_base_model(name) if free_fallback else name
    for variant in dict.fromkeys(model_name_variants(name) + model_name_variants(lookup_name)):
        if variant != original and variant in references:
            check_ratio_billing(references[variant], managed_expressions)
    result = catalog_price(lookup_name, index, qualified, canonical_index)
    if result["model_id"] != original and result["model_id"] in references:
        check_ratio_billing(references[result["model_id"]], managed_expressions)
    if free_fallback:
        result.update({"fallback": "strip-free-suffix", "lookup_name": lookup_name})
    return result


def make_plan(entries, catalog, config, routes=None, references=None, managed_expressions=None):
    index, qualified, canonical_index = source_index(catalog, config.get("providers", PROVIDERS))
    aliases = config.get("aliases", {})
    excluded = set(config.get("exclude_models", []))
    routes = routes or {}
    references = references or {entry["model_name"]: entry for entry in entries}
    changes, skipped, matched = [], [], []
    for entry in entries:
        name = entry["model_name"]
        details = []
        try:
            if name in excluded:
                raise SyncError("excluded by configuration")
            check_ratio_billing(entry, managed_expressions)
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
                details = [{key: value for key, value in route.items() if key != "active"}
                           for route in candidates]
                # Exhaust ordinary channel prices before considering any free target's base model.
                for free_fallback in (False, True):
                    if free_fallback and resolution is not None:
                        break
                    for route, detail in zip(candidates, details):
                        if route.get("error"):
                            continue
                        if is_free_model(route["target"]) != free_fallback:
                            if not free_fallback:
                                detail["error"] = "free redirect target deferred until all ordinary targets have no price"
                            continue
                        if free_fallback:
                            detail.update({"fallback": "strip-free-suffix",
                                           "lookup_name": free_base_model(route["target"])})
                        try:
                            candidate = target_price(route["target"], name, index, qualified,
                                                     canonical_index, references, free_fallback, managed_expressions)
                            detail.pop("error", None)
                            detail.update(candidate)
                            detail["selected"] = resolution is None
                            if resolution is None:
                                resolution = candidate
                                selected_channel_id = route.get("channel_id")
                        except SyncError as exc:
                            detail["error"] = str(exc)
                if resolution is None:
                    if len(details) == 1:
                        raise SyncError(details[0]["error"])
                    raise SyncError("no channel target has a supported models.dev price, including -free base fallback; model left unchanged")
            prices = resolution["prices"]
            draft = copy.deepcopy(old)
            draft.update(prices)
            if BILLING_EXPR in old and BILLING_EXPR not in prices:
                draft.pop(BILLING_EXPR)
                draft[BILLING_MODE] = "ratio"
            changed = not same_prices(old, draft)
            if changed:
                version = entry.get("version")
                if not isinstance(version, str) or not version:
                    raise SyncError("missing pricing version")
                changes.append({"model_name": name, "expected_version": version, "pricing": draft})
            match = {"model": name, "source": resolution["source"],
                     "prices": prices, "changed": changed, "targets": details}
            if selected_channel_id is not None:
                match["selected_channel_id"] = selected_channel_id
            if resolution.get("fallback"):
                match.update({"fallback": resolution["fallback"], "lookup_name": resolution["lookup_name"]})
            matched.append(match)
        except SyncError as exc:
            skipped.append({"model": name, "reason": str(exc), "targets": details})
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
                          "Accept": "application/json", "Accept-Encoding": "gzip", **(headers or {})},
                          data=None if data is None else json.dumps(data, allow_nan=False).encode())
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with build_opener(NoRedirect).open(request, timeout=60) as response:
                if response.headers.get("Content-Encoding", "").lower() == "gzip":
                    with gzip.GzipFile(fileobj=response) as stream:
                        body = stream.read(16 * 1024 * 1024 + 1)
                else:
                    body = response.read(16 * 1024 * 1024 + 1)
                if len(body) > 16 * 1024 * 1024:
                    raise SyncError("JSON response exceeds 16 MiB")
                return json.loads(body)
        except HTTPError as exc:
            if exc.code == 409:
                raise SyncError("HTTP 409: pricing changed concurrently; no overwrite") from None
            raise SyncError("upstream HTTP " + str(exc.code)) from None
        except (ValueError, OSError, EOFError) as exc:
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

    def managed_expressions(self):
        value = json_read(self.state_dir / "managed_expressions.json", {})
        if (not isinstance(value, dict) or any(not isinstance(name, str) or not isinstance(expressions, list)
                or not expressions or any(not isinstance(expr, str) or not expr for expr in expressions)
                for name, expressions in value.items())):
            raise SyncError("invalid managed expression registry")
        return value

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
                        if is_free_model(route["target"]):
                            reference_names.update(model_name_variants(free_base_model(route["target"])))
                references = {entry["model_name"]: entry for entry in self.snapshot(config, sorted(reference_names))}
                entries = [references[name] for name in names]
                managed = self.managed_expressions()
                plan = make_plan(entries, catalog, config, routes, references, managed)
                report.update({"models": len(entries), "matched": plan["matched"], "skipped": plan["skipped"],
                               "changed": len(plan["changes"]), "updated": 0})
                if apply and plan["changes"]:
                    backup_name = "pricing-before-" + datetime.now(SHANGHAI).strftime("%Y%m%d-%H%M%S-%f") + ".json"
                    json_write(self.state_dir / "backups" / backup_name,
                               {"entries": list(references.values()), "changes": plan["changes"],
                                "managed_expressions": managed})
                    report["backup"] = "backups/" + backup_name
                    # Journal both expressions before PATCH so a lost response or
                    # process restart cannot strand successfully saved tiers.
                    for change in plan["changes"]:
                        name, expression = change["model_name"], change["pricing"].get(BILLING_EXPR)
                        if expression:
                            current = references[name]["configured"].get(BILLING_EXPR)
                            previous_expr = [current] if current in managed.get(name, []) else []
                            managed[name] = list(dict.fromkeys(previous_expr + [expression]))
                    json_write(self.state_dir / "managed_expressions.json", managed)
                    self.api(config, "/api/option/model_pricing", "PATCH", {"changes": plan["changes"]})
                    report["updated"] = len(plan["changes"])
                    saved = {entry["model_name"]: entry for entry in
                             self.snapshot(config, [change["model_name"] for change in plan["changes"]])}
                    if any(saved[change["model_name"]]["configured"] != change["pricing"] for change in plan["changes"]):
                        raise SyncError("saved pricing verification failed; check backup before retrying")
                    for change in plan["changes"]:
                        name, expression = change["model_name"], change["pricing"].get(BILLING_EXPR)
                        if expression:
                            managed[name] = [expression]
                        else:
                            managed.pop(name, None)
                    json_write(self.state_dir / "managed_expressions.json", managed)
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
