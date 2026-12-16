#!/usr/bin/env python3
"""Manage the NewAPI sidebar entry injection in the shared Nginx config."""

from __future__ import annotations

import argparse
import os
import re
import shutil
from pathlib import Path

START = "# BEGIN newapi-model-status-nav managed injection"
END = "# END newapi-model-status-nav managed injection"
EMBED_START = "# BEGIN newapi-model-status-embed-only"
EMBED_END = "# END newapi-model-status-embed-only"
SCRIPT_TAG = '<script defer src="/api/enhancements/model-status/nav.js"></script>'
REPLACE_TAG = 'id="root" translate="no" class="notranslate"></div>'


def block_end(content: str, opening_brace: int) -> int:
    depth = 1
    cursor = opening_brace + 1
    while cursor < len(content) and depth:
        if content[cursor] == "{":
            depth += 1
        elif content[cursor] == "}":
            depth -= 1
        cursor += 1
    if depth:
        raise SystemExit("unterminated Nginx block")
    return cursor


def matching_locations(content: str) -> list[tuple[int, str]]:
    results = []
    for server in re.finditer(r"(?m)^(?P<indent>[ \t]*)server\s*\{", content):
        server_end = block_end(content, server.end() - 1)
        server_text = content[server.start():server_end]
        has_model_status_page = (
            re.search(r"(?m)^\s*location\s*=\s*/model-status\s*\{", server_text)
            and re.search(r"(?m)^\s*alias\s+/usr/share/nginx/html/model-status\.html\s*;", server_text)
        )
        if not has_model_status_page:
            continue
        body_start = server.end()
        body_end = server_end - 1
        body = content[body_start:body_end]
        for location in re.finditer(r"(?m)^(?P<indent>[ \t]*)location\s+/\s*\{", body):
            location_end = block_end(body, location.end() - 1)
            location_text = body[location.start():location_end]
            if re.search(r"(?m)^\s*proxy_pass\s+http://new-api:3000\s*;", location_text):
                results.append((body_start + location.end(), location.group("indent")))
    return results


def inject_block(indent: str) -> str:
    inner = indent + "    "
    return "\n".join([
        inner + START,
        inner + 'proxy_set_header Accept-Encoding "";',
        inner + "sub_filter_once on;",
        inner + f"sub_filter '{REPLACE_TAG}' '{REPLACE_TAG}{SCRIPT_TAG}';",
        inner + END,
    ])


def guard_model_status_page(content: str) -> str:
    insertions = []
    for server in re.finditer(r"(?m)^(?P<indent>[ \t]*)server\s*\{", content):
        server_end = block_end(content, server.end() - 1)
        body_start = server.end()
        body = content[body_start:server_end - 1]
        for location in re.finditer(r"(?m)^(?P<indent>[ \t]*)location\s*=\s*/model-status\s*\{", body):
            location_end = block_end(body, location.end() - 1)
            location_text = body[location.start():location_end]
            if not re.search(r"(?m)^\s*alias\s+/usr/share/nginx/html/model-status\.html\s*;", location_text):
                continue
            if EMBED_START in location_text:
                continue
            inner = location.group("indent") + "    "
            guard = "\n".join([
                inner + EMBED_START,
                inner + 'if ($arg_embed != "1") { return 404; }',
                inner + EMBED_END,
            ])
            insertions.append((body_start + location.end(), guard))

    if not insertions:
        return content
    for position, guard in reversed(insertions):
        content = content[:position] + "\n" + guard + content[position:]
    return content


def write_config(path: Path, content: str, mode: int) -> None:
    with path.open("w", encoding="utf-8") as output:
        output.write(content)
        output.flush()
        os.fsync(output.fileno())
    os.chmod(path, mode)


def update(path: Path, action: str) -> None:
    original = path.read_text(encoding="utf-8")
    start_count = original.count(START)
    end_count = original.count(END)
    if start_count != end_count or start_count > 2:
        raise SystemExit("managed NewAPI Nginx markers are incomplete or duplicated")

    marker_pattern = re.compile(
        r"(?m)^[ \t]*" + re.escape(START) + r".*?^[ \t]*" + re.escape(END) + r"\n?",
        re.S,
    )
    updated = marker_pattern.sub("", original)
    embed_guard_pattern = re.compile(
        r"(?m)^[ \t]*" + re.escape(EMBED_START) + r".*?^[ \t]*" + re.escape(EMBED_END) + r"\n?",
        re.S,
    )
    updated = embed_guard_pattern.sub("", updated)
    if action == "install":
        updated = guard_model_status_page(updated)
        locations = matching_locations(updated)
        if not locations:
            raise SystemExit("NewAPI server block with its model-status page was not found")
        for start, indent in reversed(locations):
            injection = "\n" + inject_block(indent)
            updated = updated[:start] + injection + updated[start:]

    if updated == original:
        return
    mode = path.stat().st_mode & 0o777
    backup = path.with_name(path.name + ".before-model-status-nav")
    if not backup.exists():
        shutil.copy2(path, backup)
    write_config(path, updated, mode)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices={"install", "remove"})
    parser.add_argument("config", type=Path)
    args = parser.parse_args()
    update(args.config, args.action)


if __name__ == "__main__":
    main()
