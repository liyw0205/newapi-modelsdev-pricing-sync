#!/usr/bin/env python3
"""Minimal Futu-compatible model-status embed API for official NewAPI."""

from __future__ import annotations

import json
import gzip
import logging
import math
import os
import sqlite3
import threading
import time
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from pricing_sync import PricingSync

DB_PATH = os.environ.get("DB_PATH", "/data/one-api.db")
LISTEN_HOST = os.environ.get("LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8080"))
CACHE_LOCK = threading.Lock()
CACHE_READY = threading.Condition(CACHE_LOCK)
CACHE: Dict[str, Any] = {"key": "", "expires_at": 0.0, "data": [], "building": False, "snapshots": {}}
OPTIONS_CACHE_LOCK = threading.Lock()
OPTIONS_CACHE_READY = threading.Condition(OPTIONS_CACHE_LOCK)
OPTIONS_CACHE_REFRESH_LOCK = threading.Lock()
OPTIONS_CACHE: Dict[str, Any] = {"expires_at": 0.0, "retry_after": 0.0, "data": None, "building": False}
STATUS_REFRESH_SECONDS = 30 * 60

LOG_TYPE_CONSUME = 2
LOG_TYPE_ERROR = 5
NAV_SCRIPT = Path(__file__).with_name("model_status_nav.js")


def now_ts() -> int:
    return int(time.time())


def connect_ro() -> sqlite3.Connection:
    uri = f"file:{DB_PATH}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
    except sqlite3.Error:
        pass
    return conn


def option_map(conn: sqlite3.Connection) -> Dict[str, str]:
    rows = conn.execute("SELECT key, value FROM options").fetchall()
    return {str(r["key"]): str(r["value"] or "") for r in rows}


def read_runtime_options() -> Dict[str, str]:
    conn = connect_ro()
    try:
        return option_map(conn)
    finally:
        conn.close()


def refresh_runtime_options() -> Dict[str, str]:
    with OPTIONS_CACHE_REFRESH_LOCK:
        with OPTIONS_CACHE_READY:
            cached = OPTIONS_CACHE.get("data")
            if isinstance(cached, dict) and OPTIONS_CACHE["expires_at"] > time.time():
                return dict(cached)
        try:
            data = read_runtime_options()
        except Exception:
            with OPTIONS_CACHE_READY:
                OPTIONS_CACHE.update(building=False, retry_after=time.time() + STATUS_REFRESH_SECONDS)
                OPTIONS_CACHE_READY.notify_all()
            raise
        with OPTIONS_CACHE_READY:
            OPTIONS_CACHE.update(data=dict(data), expires_at=time.time() + STATUS_REFRESH_SECONDS,
                                 retry_after=0.0, building=False)
            OPTIONS_CACHE_READY.notify_all()
        return data


def runtime_options() -> Dict[str, str]:
    """Serve cached options; refresh expired values without delaying requests."""
    with OPTIONS_CACHE_READY:
        cached = OPTIONS_CACHE.get("data")
        if isinstance(cached, dict) and OPTIONS_CACHE["expires_at"] > time.time():
            return dict(cached)
        stale = dict(cached) if isinstance(cached, dict) else None
        if stale is None and OPTIONS_CACHE.get("retry_after", 0.0) > time.time():
            raise RuntimeError("model-status options are temporarily unavailable")
        if OPTIONS_CACHE["building"]:
            if stale is not None:
                return stale
            OPTIONS_CACHE_READY.wait_for(lambda: isinstance(OPTIONS_CACHE.get("data"), dict), timeout=30)
            cached = OPTIONS_CACHE.get("data")
            if isinstance(cached, dict):
                return dict(cached)
            raise RuntimeError("model-status options are unavailable")
        OPTIONS_CACHE["building"] = True

    if stale is not None:
        def refresh_stale() -> None:
            try:
                refresh_runtime_options()
            except Exception as exc:  # noqa: BLE001
                with OPTIONS_CACHE_READY:
                    OPTIONS_CACHE["building"] = False
                    OPTIONS_CACHE["retry_after"] = time.time() + STATUS_REFRESH_SECONDS
                    OPTIONS_CACHE_READY.notify_all()
                logging.getLogger("model-status").warning("options refresh failed: %s", type(exc).__name__)

        threading.Thread(target=refresh_stale, name="model-status-options-refresh", daemon=True).start()
        return stale
    try:
        refresh_runtime_options()
    except Exception:
        with OPTIONS_CACHE_READY:
            OPTIONS_CACHE["building"] = False
            OPTIONS_CACHE["retry_after"] = time.time() + STATUS_REFRESH_SECONDS
            OPTIONS_CACHE_READY.notify_all()
        raise
    with OPTIONS_CACHE_READY:
        return dict(OPTIONS_CACHE["data"] or {})


def opt_bool(options: Dict[str, str], key: str, default: bool = False) -> bool:
    raw = options.get(key)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def opt_int(options: Dict[str, str], key: str, default: int) -> int:
    raw = options.get(key)
    if raw is None or raw == "":
        return default
    try:
        return int(float(raw))
    except ValueError:
        return default


def opt_float(options: Dict[str, str], key: str, default: float) -> float:
    raw = options.get(key)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def opt_json(options: Dict[str, str], key: str, default: Any) -> Any:
    raw = options.get(key)
    if raw is None or raw == "":
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def rounded_percent(value: float) -> float:
    return round(value * 100) / 100.0


def thresholds(options: Dict[str, str]) -> Tuple[float, float]:
    green = opt_float(options, "enhancement_setting.model_status_green_threshold", 95.0)
    yellow = opt_float(options, "enhancement_setting.model_status_yellow_threshold", 80.0)
    if green <= 0 or green > 100:
        green = 95.0
    if yellow <= 0 or yellow > 100:
        yellow = 80.0
    if green < yellow:
        green = yellow
    return green, yellow


def slot_minutes(options: Dict[str, str]) -> int:
    minutes = opt_int(options, "enhancement_setting.model_status_slot_minutes", 30)
    if minutes <= 0:
        minutes = 30
    return max(5, min(24 * 60, minutes))


def refresh_seconds(options: Dict[str, str]) -> int:
    # Status snapshots are intentionally refreshed on a fixed 30-minute cadence.
    return STATUS_REFRESH_SECONDS


def hide_threshold(options: Dict[str, str]) -> int:
    return max(0, opt_int(options, "enhancement_setting.model_status_request_count_hide_threshold", 2))


def window_minutes(options: Dict[str, str]) -> int:
    # 0 = today; otherwise minutes. Stored value 1440 means 24h in current DB.
    return opt_int(options, "enhancement_setting.model_status_time_window_mins", 1440)


def window_key_from_minutes(minutes: int) -> str:
    if minutes <= 0:
        return "today"
    if minutes <= 24 * 60:
        return "24h"
    if minutes <= 7 * 24 * 60:
        return "7d"
    return "30d"


WINDOW_PRESETS = {
    "today": 0,
    "24h": 24 * 60,
    "7d": 7 * 24 * 60,
    "30d": 30 * 24 * 60,
}


def normalize_window_override(value: Optional[str]) -> Optional[int]:
    """Convert a public query value into one of the supported time windows."""
    if value is None:
        return None
    raw = str(value).strip().lower()
    if raw in WINDOW_PRESETS:
        return WINDOW_PRESETS[raw]
    # Also accept the numeric values emitted by the config endpoint.
    try:
        minutes = int(raw)
    except (TypeError, ValueError):
        raise ValueError("invalid time window") from None
    if minutes in WINDOW_PRESETS.values():
        return minutes
    raise ValueError("invalid time window")


def resolve_window(minutes: int, slot_secs: int) -> Dict[str, Any]:
    end = now_ts()
    key = window_key_from_minutes(minutes)
    if minutes <= 0:
        local = time.localtime(end)
        start = int(time.mktime((local.tm_year, local.tm_mon, local.tm_mday, 0, 0, 0, 0, 0, -1)))
        seconds = max(1, end - start)
        slot_count = max(1, int(math.ceil(seconds / slot_secs)))
        label = "今日"
        mins = max(1, int(math.ceil(seconds / 60)))
    else:
        start = end - minutes * 60
        slot_count = max(1, int(math.ceil((end - start) / slot_secs)))
        label = key
        mins = minutes
        if key == "24h":
            label = "24h"
        elif key == "7d":
            label = "7天"
        elif key == "30d":
            label = "30天"
    return {
        "key": key,
        "label": label,
        "start": start,
        "end": end,
        "slot_count": slot_count,
        "slot_seconds": slot_secs,
        "minutes": mins,
    }


def status_color(success_rate: float, total: int, green: float, yellow: float) -> str:
    if total == 0 or success_rate >= green:
        return "green"
    if success_rate >= yellow:
        return "yellow"
    return "red"


def legacy_status(color: str) -> str:
    return {"green": "healthy", "yellow": "degraded", "red": "outage"}.get(color, "unknown")


def parse_frt(other: str) -> float:
    other = (other or "").strip()
    if not other:
        return 0.0
    try:
        data = json.loads(other)
    except json.JSONDecodeError:
        return 0.0
    frt = data.get("frt")
    try:
        value = float(frt)
    except (TypeError, ValueError):
        return 0.0
    return value if value > 0 else 0.0


def token_counts(prompt_tokens: Any, completion_tokens: Any, other: str) -> Tuple[int, int, int]:
    """Return normalized input, output and cache token counts from a log row."""
    try:
        input_tokens = max(0, int(prompt_tokens or 0))
    except (TypeError, ValueError):
        input_tokens = 0
    try:
        output_tokens = max(0, int(completion_tokens or 0))
    except (TypeError, ValueError):
        output_tokens = 0

    try:
        data = json.loads(other or "{}")
    except (TypeError, json.JSONDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}

    def number(*keys: str) -> int:
        for key in keys:
            try:
                value = int(data.get(key) or 0)
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value
        return 0

    cache_read = number("cache_tokens", "cache_read_input_tokens")
    cache_write = number("cache_write_tokens")
    if cache_write <= 0:
        cache_write = number("cache_creation_tokens")
        if cache_write <= 0:
            cache_write = number("cache_creation_tokens_5m") + number("cache_creation_tokens_1h")
    cache = cache_read + cache_write

    # NewAPI writes this normalized value when the upstream usage semantics are
    # known. It prevents Claude's cache tokens from being omitted or counted twice.
    normalized_input = number("input_tokens_total")
    admin_info = data.get("admin_info")
    billing_path = admin_info.get("usage_billing_path", "") if isinstance(admin_info, dict) else ""
    if normalized_input > 0:
        input_tokens = normalized_input
    elif "anthropic" in str(billing_path).lower():
        input_tokens += cache
    return input_tokens, output_tokens, cache


def output_speed(completion_tokens: int, use_time: int, is_stream: int, frt_ms: float) -> float:
    if completion_tokens <= 0 or use_time <= 0:
        return 0.0
    duration = float(use_time)
    if is_stream and frt_ms > 0:
        first = frt_ms / 1000.0
        if 0 < first < duration:
            duration -= first
    if duration <= 0:
        return 0.0
    return completion_tokens / duration


def ignored_error_keywords(options: Dict[str, str]) -> List[str]:
    if not opt_bool(options, "enhancement_setting.model_status_ignore_error_keywords_enabled", False):
        return []
    raw = opt_json(options, "enhancement_setting.model_status_ignored_error_keywords", [])
    if not isinstance(raw, list):
        return []
    out: List[str] = []
    seen = set()
    for item in raw:
        text = str(item or "").strip().lower()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
    return out


def should_ignore_error(content: str, other: str, keywords: List[str]) -> bool:
    if not keywords:
        return False
    hay = f"{content or ''}\n{other or ''}".lower()
    return any(k in hay for k in keywords)


def parse_model_mapping(raw: Any) -> Dict[str, str]:
    if not raw:
        return {}
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, json.JSONDecodeError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {
        str(key): str(target).strip()
        for key, target in value.items()
        if str(key).strip() and isinstance(target, str) and target.strip()
    }


def resolve_model_mapping(model: str, mapping: Dict[str, str]) -> Dict[str, Optional[str]]:
    """Resolve NewAPI's per-channel mapping while preserving the complete chain."""
    current = model.strip()
    chain = [current]
    visited = {current.casefold()}
    while mapping:
        target = mapping.get(current)
        if target is None:
            folded = current.casefold()
            target = next((value for key, value in mapping.items() if key.casefold() == folded), None)
        target = (target or "").strip()
        if not target or target.casefold() == current.casefold():
            break
        if target.casefold() in visited:
            return {
                "key": "mapping-cycle:" + model.casefold(),
                "mapping_label": "→".join(chain) + "→" + target + "（循环）",
                "upstream_model": None,
            }
        chain.append(target)
        visited.add(target.casefold())
        current = target
    if len(chain) == 1:
        return {"key": "direct", "mapping_label": "直连", "upstream_model": None}
    label = "→".join(chain)
    return {"key": "chain:" + label.casefold(), "mapping_label": label, "upstream_model": current}


def load_targets(conn: sqlite3.Connection, options: Dict[str, str]) -> List[Tuple[str, str]]:
    usable = opt_json(options, "UserUsableGroups", {})
    if not isinstance(usable, dict):
        usable = {}
    usable_keys = {str(k) for k in usable.keys()}

    display_raw = options.get("group_ratio_setting.group_display")
    display_map: Optional[Dict[str, bool]]
    if display_raw:
        parsed = opt_json(options, "group_ratio_setting.group_display", None)
        if isinstance(parsed, dict):
            display_map = {str(k): bool(v) for k, v in parsed.items()}
        else:
            display_map = {"default": True, "vip": True, "svip": True}
    else:
        # Official image usually has no group_display option.
        # Fall back to all usable groups so the about page is useful.
        display_map = None

    rows = conn.execute(
        """
        SELECT abilities."group" AS grp, abilities.model AS model
        FROM abilities
        JOIN channels ON channels.id = abilities.channel_id
        WHERE abilities.enabled = 1 AND channels.status = 1
        """
    ).fetchall()

    seen = set()
    targets: List[Tuple[str, str]] = []
    for row in rows:
        group = (row["grp"] or "default").strip() or "default"
        model = (row["model"] or "").strip()
        if not model:
            continue
        if usable_keys and group not in usable_keys:
            continue
        if display_map is None:
            # No explicit display map: allow all usable groups.
            pass
        elif not display_map.get(group, False):
            continue
        key = (group, model)
        if key in seen:
            continue
        seen.add(key)
        targets.append(key)
    targets.sort(key=lambda x: (x[0], x[1]))
    return targets


def empty_status(group: str, model: str, window: Dict[str, Any], green: float, yellow: float) -> Dict[str, Any]:
    slots = []
    for i in range(window["slot_count"]):
        start = window["start"] + i * window["slot_seconds"]
        end = start + window["slot_seconds"]
        if i == window["slot_count"] - 1 or end > window["end"]:
            end = window["end"]
        slots.append(
            {
                "slot": i,
                "start_time": start,
                "end_time": end,
                "total_requests": 0,
                "success_count": 0,
                "error_count": 0,
                "success_rate": 100.0,
                "status": "green",
            }
        )
    return {
        "model_name": model,
        "group": group,
        "group_name": group,
        "display_name": model,
        "time_window": window["key"],
        "total_requests": 0,
        "success_count": 0,
        "error_count": 0,
        "success_rate": 100.0,
        "current_status": "green",
        "slot_data": slots,
        "generated_at": now_ts(),
        "status": "healthy",
        "requests": 0,
        "error_rate": 0.0,
        "quota": 0,
        "avg_use_time": 0.0,
        "prompt_tokens": 0,
        "input_tokens": 0,
        "completion_tokens": 0,
        "cache_tokens": 0,
        "total_tokens": 0,
        "recent_avg_first_response_time": 0.0,
        "recent_avg_output_token_speed": 0.0,
        "last_request_at": 0,
        "time_window_minutes": window["minutes"],
        "_mappings": {},
    }


def ensure_mapping(item: Dict[str, Any], mapping: Dict[str, Optional[str]]) -> Dict[str, Any]:
    mappings = item.setdefault("_mappings", {})
    key = str(mapping["key"])
    if key not in mappings:
        mappings[key] = {
            "mapping_label": mapping["mapping_label"],
            "upstream_model": mapping["upstream_model"],
            "total_requests": 0,
            "success_count": 0,
            "error_count": 0,
        }
    return mappings[key]


def add_mapping_log(mapping: Dict[str, Any], row: sqlite3.Row) -> None:
    mapping["total_requests"] += 1
    if int(row["type"]) == LOG_TYPE_CONSUME:
        mapping["success_count"] += 1
    else:
        mapping["error_count"] += 1


def add_log(
    item: Dict[str, Any], row: sqlite3.Row, window: Dict[str, Any],
    mapping: Dict[str, Optional[str]],
) -> None:
    created = int(row["created_at"] or 0)
    slot_index = int((created - window["start"]) // window["slot_seconds"])
    slot_index = min(max(0, slot_index), len(item["slot_data"]) - 1)
    slot = item["slot_data"][slot_index]
    slot["total_requests"] += 1
    item["total_requests"] += 1
    item["last_request_at"] = max(item["last_request_at"], created)
    add_mapping_log(ensure_mapping(item, mapping), row)
    if int(row["type"]) == LOG_TYPE_CONSUME:
        slot["success_count"] += 1
        item["success_count"] += 1
        item["quota"] += int(row["quota"] or 0)
        input_tokens, output_tokens, cache_tokens = token_counts(
            row["prompt_tokens"], row["completion_tokens"], row["other"]
        )
        item["prompt_tokens"] += input_tokens
        item["input_tokens"] += input_tokens
        item["completion_tokens"] += output_tokens
        item["cache_tokens"] += cache_tokens
        item["total_tokens"] += input_tokens + output_tokens
        item["_use_time_total"] = item.get("_use_time_total", 0) + int(row["use_time"] or 0)
    else:
        slot["error_count"] += 1
        item["error_count"] += 1


def finish_status(item: Dict[str, Any], recent: List[sqlite3.Row], green: float, yellow: float) -> None:
    total = int(item["total_requests"])
    success = int(item["success_count"])
    error = int(item["error_count"])
    item["success_rate"] = rounded_percent(success / total * 100.0) if total else 100.0
    item["error_rate"] = rounded_percent(error / total * 100.0) if total else 0.0
    if success:
        item["avg_use_time"] = rounded_percent(item.get("_use_time_total", 0) / success)
    item["current_status"] = status_color(item["success_rate"], total, green, yellow)
    item["status"] = legacy_status(item["current_status"])
    item["requests"] = success
    item["generated_at"] = now_ts()
    for slot in item["slot_data"]:
        count = int(slot["total_requests"])
        slot["success_rate"] = rounded_percent(slot["success_count"] / count * 100.0) if count else 100.0
        slot["status"] = status_color(slot["success_rate"], count, green, yellow)

    frts, speeds = [], []
    for row in recent:
        frt = parse_frt(row["other"])
        if frt > 0:
            frts.append(frt)
        speed = output_speed(
            int(row["completion_tokens"] or 0), int(row["use_time"] or 0),
            int(row["is_stream"] or 0), frt,
        )
        if speed > 0:
            speeds.append(speed)
    if frts:
        item["recent_avg_first_response_time"] = sum(frts) / len(frts)
    if speeds:
        item["recent_avg_output_token_speed"] = sum(speeds) / len(speeds)
    item.pop("_use_time_total", None)
    mapping_rows = []
    for mapping in item.pop("_mappings", {}).values():
        mapping_total = int(mapping["total_requests"])
        mapping_success = int(mapping["success_count"])
        mapping["success_rate"] = rounded_percent(mapping_success / mapping_total * 100.0) if mapping_total else 100.0
        mapping["current_status"] = status_color(mapping["success_rate"], mapping_total, green, yellow)
        mapping_rows.append(mapping)
    item["mappings"] = sorted(
        mapping_rows,
        key=lambda value: (-int(value["total_requests"]), str(value["mapping_label"]).casefold()),
    )


def build_statuses(window_override: Optional[str] = None) -> List[Dict[str, Any]]:
    override_minutes = normalize_window_override(window_override)
    conn = connect_ro()
    try:
        options = runtime_options()
        if not opt_bool(options, "enhancement_setting.public_embed_enabled", True):
            raise PermissionError("public embed disabled")

        green, yellow = thresholds(options)
        slot_mins = slot_minutes(options)
        win_mins = window_minutes(options) if override_minutes is None else override_minutes
        window = resolve_window(win_mins, slot_mins * 60)
        hide = hide_threshold(options)
        keywords = ignored_error_keywords(options)
        targets = load_targets(conn, options)
        target_set = set(targets)
        channel_names = {
            int(row["id"]): str(row["name"] or f"渠道 #{row['id']}")
            for row in conn.execute("SELECT id, name FROM channels")
        }
        channel_mappings = {
            int(row["id"]): parse_model_mapping(row["model_mapping"])
            for row in conn.execute("SELECT id, model_mapping FROM channels")
        }
        channel_targets = conn.execute(
            """
            SELECT abilities."group" AS grp, abilities.model, abilities.channel_id
            FROM abilities JOIN channels ON channels.id = abilities.channel_id
            WHERE abilities.enabled = 1 AND channels.status = 1
            """
        ).fetchall()

        rows = conn.execute(
            """
            SELECT model_name, "group" AS grp, channel_id, type, created_at, quota,
                   prompt_tokens, completion_tokens, use_time, is_stream,
                   content, other
            FROM logs
            WHERE created_at >= ? AND created_at <= ?
              AND type IN (?, ?)
              AND model_name IS NOT NULL
              AND model_name <> ''
            """,
            (window["start"], window["end"], LOG_TYPE_CONSUME, LOG_TYPE_ERROR),
        ).fetchall()

        # recent metrics: last 10 consume logs per target overall (not limited by window in Futu)
        recent_rows = conn.execute(
            """
            SELECT model_name, "group" AS grp, channel_id, created_at, completion_tokens, use_time, is_stream, other
            FROM logs
            WHERE type = ?
              AND model_name IS NOT NULL
              AND model_name <> ''
            ORDER BY created_at DESC, id DESC
            LIMIT 5000
            """,
            (LOG_TYPE_CONSUME,),
        ).fetchall()
    finally:
        conn.close()

    bucket: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for group, model in targets:
        bucket[(group, model)] = empty_status(group, model, window, green, yellow)

    channels: Dict[Tuple[str, str, int], Dict[str, Any]] = {}

    def model_mapping(group: str, model: str, channel_id: int) -> Dict[str, Optional[str]]:
        return resolve_model_mapping(model, channel_mappings.get(channel_id, {}))

    def channel_status(group: str, model: str, channel_id: int) -> Dict[str, Any]:
        key = (group, model, channel_id)
        if key not in channels:
            item = empty_status(group, model, window, green, yellow)
            item["channel_id"] = channel_id
            item["channel_name"] = channel_names.get(
                channel_id, f"已删除渠道 #{channel_id}" if channel_id else "未知渠道"
            )
            channels[key] = item
            mapping = model_mapping(group, model, channel_id)
            ensure_mapping(item, mapping)
            ensure_mapping(bucket[(group, model)], mapping)
        return channels[key]

    for row in channel_targets:
        group = (row["grp"] or "default").strip() or "default"
        model = (row["model"] or "").strip()
        if (group, model) in target_set:
            channel_status(group, model, int(row["channel_id"] or 0))

    for row in rows:
        model = (row["model_name"] or "").strip()
        group = (row["grp"] or "default").strip() or "default"
        key = (group, model)
        if key not in target_set:
            continue
        log_type = int(row["type"] or 0)
        if log_type == LOG_TYPE_ERROR and should_ignore_error(row["content"], row["other"], keywords):
            continue

        channel_id = int(row["channel_id"] or 0)
        mapping = model_mapping(group, model, channel_id)
        add_log(bucket[key], row, window, mapping)
        add_log(channel_status(group, model, channel_id), row, window, mapping)

    recent_acc: Dict[Tuple[str, str], List[sqlite3.Row]] = defaultdict(list)
    recent_channels: Dict[Tuple[str, str, int], List[sqlite3.Row]] = defaultdict(list)
    for row in recent_rows:
        model = (row["model_name"] or "").strip()
        group = (row["grp"] or "default").strip() or "default"
        key = (group, model)
        if key not in target_set:
            continue
        if len(recent_acc[key]) < 10:
            recent_acc[key].append(row)
        channel_key = (group, model, int(row["channel_id"] or 0))
        if channel_key in channels and len(recent_channels[channel_key]) < 10:
            recent_channels[channel_key].append(row)

    for key, item in channels.items():
        finish_status(item, recent_channels[key], green, yellow)
        bucket[key[:2]].setdefault("channels", []).append(item)

    out: List[Dict[str, Any]] = []
    for key in targets:
        item = bucket[key]
        finish_status(item, recent_acc[key], green, yellow)
        item.setdefault("channels", []).sort(key=lambda c: (-c["total_requests"], c["channel_id"]))
        if item["total_requests"] > hide:
            out.append(item)
    return out


def get_cached_statuses(window_override: Optional[str] = None, force: bool = False) -> List[Dict[str, Any]]:
    override_minutes = normalize_window_override(window_override)
    options = runtime_options()
    green, yellow = thresholds(options)
    effective_window = window_minutes(options) if override_minutes is None else override_minutes
    key = "|".join(
        [
            window_key_from_minutes(effective_window),
            str(slot_minutes(options)),
            str(green),
            str(yellow),
            str(hide_threshold(options)),
            options.get("UserUsableGroups", ""),
            options.get("group_ratio_setting.group_display", ""),
        ]
    )

    def refresh(entry: Dict[str, Any]) -> None:
        try:
            data = build_statuses(window_override) if window_override is not None else build_statuses()
        except Exception as exc:  # noqa: BLE001
            with CACHE_READY:
                entry["error"] = exc
                entry["retry_after"] = time.time() + STATUS_REFRESH_SECONDS
                entry["building"] = False
                CACHE["building"] = False
                CACHE_READY.notify_all()
            return
        with CACHE_READY:
            entry.update(data=list(data), expires_at=time.time() + STATUS_REFRESH_SECONDS,
                         retry_after=0.0, building=False, error=None)
            CACHE.update(key=key, expires_at=entry["expires_at"], data=list(data), building=False)
            CACHE_READY.notify_all()

    with CACHE_READY:
        snapshots = CACHE.setdefault("snapshots", {})
        entry = snapshots.get(key)
        if entry is None and CACHE.get("key") == key:
            entry = {
                "data": list(CACHE.get("data") or []),
                "expires_at": float(CACHE.get("expires_at") or 0),
                "building": bool(CACHE.get("building")),
                "window_minutes": effective_window,
                "error": None,
            }
            snapshots[key] = entry
        if entry is None:
            entry = {"data": [], "expires_at": 0.0, "retry_after": 0.0, "building": False,
                     "window_minutes": effective_window, "error": None}
            snapshots[key] = entry

        if not force and entry["expires_at"] > time.time():
            return list(entry["data"])

        has_stale_data = bool(entry["data"])
        if not force and entry.get("retry_after", 0.0) > time.time():
            if has_stale_data:
                return list(entry["data"])
            raise RuntimeError("model-status snapshot is temporarily unavailable") from entry.get("error")
        if not entry["building"]:
            entry["building"] = True
            CACHE["building"] = True
            threading.Thread(target=refresh, args=(entry,), name="model-status-refresh", daemon=True).start()
        if has_stale_data and not force:
            return list(entry["data"])

        while entry["building"]:
            CACHE_READY.wait(timeout=0.5)
        if entry.get("error") is not None and not entry["data"]:
            raise RuntimeError("model-status snapshot refresh failed") from entry["error"]
        return list(entry["data"])


def warm_status_cache() -> None:
    try:
        get_cached_statuses()
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("model-status").warning("initial cache warm failed: %s", type(exc).__name__)


def status_refresh_loop() -> None:
    warm_status_cache()
    while True:
        time.sleep(STATUS_REFRESH_SECONDS)
        try:
            options = refresh_runtime_options()
            with CACHE_READY:
                windows = sorted({entry["window_minutes"] for entry in CACHE.get("snapshots", {}).values()})
            if not windows:
                windows = [window_minutes(options)]
            for minutes in windows:
                get_cached_statuses(str(minutes), force=True)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger("model-status").warning("scheduled cache refresh failed: %s", type(exc).__name__)


def build_config() -> Dict[str, Any]:
    options = runtime_options()

    if not opt_bool(options, "enhancement_setting.public_embed_enabled", True):
        raise PermissionError("public embed disabled")

    green, yellow = thresholds(options)
    refresh = refresh_seconds(options)
    win_mins = window_minutes(options)
    current_window = window_key_from_minutes(win_mins)
    return {
        "site_title": options.get("enhancement_setting.model_status_site_title", "") or "Model Status",
        "theme": options.get("enhancement_setting.model_status_theme", "") or "light",
        "refresh_interval": refresh,
        "refresh_interval_minutes": max(1, refresh // 60),
        "slot_minutes": slot_minutes(options),
        "green_threshold": green,
        "yellow_threshold": yellow,
        "sort_mode": options.get("enhancement_setting.model_status_sort_mode", "") or "name",
        "selected_models": opt_json(options, "enhancement_setting.selected_models", []),
        "time_window_minutes": win_mins,
        "time_windows": [
            {"label": "今日", "value": "today", "minutes": 0},
            {"label": "24h", "value": "24h", "minutes": 24 * 60},
            {"label": "7天", "value": "7d", "minutes": 7 * 24 * 60},
            {"label": "30天", "value": "30d", "minutes": 30 * 24 * 60},
        ],
        "default_window": "24h",
        "current_window": current_window,
        "public_embed_enabled": True,
        "public_url_path": "/model-status",
        "server_address": options.get("ServerAddress", ""),
        "model_status_request_count_hide_threshold": hide_threshold(options),
        "public": True,
        "injected": True,
        "inject_source": "newapi-inject",
    }


def json_response(handler: BaseHTTPRequestHandler, code: int, payload: Dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    compressed = "gzip" in handler.headers.get("Accept-Encoding", "").lower() and len(body) >= 512
    if compressed:
        body = gzip.compress(body, compresslevel=5)
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Vary", "Accept-Encoding")
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Cross-Origin-Resource-Policy", "cross-origin")
    if compressed:
        handler.send_header("Content-Encoding", "gzip")
    handler.end_headers()
    handler.wfile.write(body)


def javascript_response(handler: BaseHTTPRequestHandler) -> None:
    try:
        body = NAV_SCRIPT.read_bytes()
    except OSError:
        return json_response(handler, 500, {"success": False, "message": "navigation script unavailable"})
    handler.send_response(200)
    handler.send_header("Content-Type", "application/javascript; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    handler.wfile.write(body)


class Handler(BaseHTTPRequestHandler):
    server_version = "newapi-model-status/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep container logs concise.
        sys_stderr = os.environ.get("INJECT_DEBUG")
        if sys_stderr:
            super().log_message(fmt, *args)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        try:
            if path in {
                "/api/enhancements/model-status/nav.js",
                "/enhancements/model-status/nav.js",
                "/nav.js",
            }:
                return javascript_response(self)

            if path in {
                "/api/enhancements/model-status/embed/config",
                "/enhancements/model-status/embed/config",
                "/config",
            }:
                data = build_config()
                return json_response(self, 200, {"success": True, "message": "", "data": data})

            if path in {
                "/api/enhancements/model-status/embed/status/all",
                "/enhancements/model-status/embed/status/all",
                "/status/all",
            }:
                values = parse_qs(parsed.query).get("window", [None])
                force = parse_qs(parsed.query).get("refresh", ["0"])[0] == "1"
                data = get_cached_statuses(values[0], force=force)
                return json_response(self, 200, {"success": True, "message": "", "data": data})

            if path in {"/healthz", "/health"}:
                return json_response(self, 200, {"success": True, "message": "ok", "data": {"db": DB_PATH}})

            return json_response(self, 404, {"success": False, "message": f"Invalid URL (GET {self.path})"})
        except PermissionError as exc:
            return json_response(self, 200, {"success": False, "message": str(exc)})
        except Exception as exc:  # noqa: BLE001
            return json_response(self, 200, {"success": False, "message": str(exc)})


def main() -> None:
    if not os.path.exists(DB_PATH):
        raise SystemExit(f"db not found: {DB_PATH}")
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    syncer = PricingSync()
    try:
        syncer.start()
    except Exception as exc:
        logging.getLogger("pricing-sync").error("scheduler unavailable: %s", type(exc).__name__)
    threading.Thread(target=status_refresh_loop, name="model-status-refresh-loop", daemon=True).start()
    print(f"model-status inject listening on {LISTEN_HOST}:{LISTEN_PORT}, db={DB_PATH}", flush=True)
    try:
        server.serve_forever()
    finally:
        syncer.stop.set()
        server.server_close()


if __name__ == "__main__":
    main()
