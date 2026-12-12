#!/usr/bin/env python3
"""Provision a dedicated scoped PAT locally; never print its plaintext."""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time

from pricing_sync import PROVIDERS, json_read, json_write

NAME = "models.dev daily pricing sync"
SCOPES = ["option:read", "option:write"]


def configure(db, path, action):
    path = Path(path)
    with closing(sqlite3.connect(db, timeout=30)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        admins = conn.execute("SELECT id FROM users WHERE role = 100 AND status = 1").fetchall()
        if len(admins) != 1:
            raise RuntimeError("expected exactly one enabled root administrator")
        user_id = admins[0][0]
        config = json_read(path)
        if config:
            fingerprint = hashlib.sha256(config["admin_token"].encode()).hexdigest()
            token = conn.execute("SELECT id, user_id, scopes, expires_at FROM user_access_tokens WHERE token_hash = ?",
                                 (fingerprint,)).fetchone()
            if not token or token[1] != user_id or json.loads(token[2]) != SCOPES or (token[3] and token[3] <= time.time()):
                raise RuntimeError("configured dedicated PAT is revoked, expired or changed; refusing to replace it silently")
            if config["admin_user_id"] != user_id:
                raise RuntimeError("configured admin ID does not match the PAT owner")
            if action in {"enable", "disable"}:
                config["enabled"] = action == "enable"
                json_write(path, config)
            os.chmod(path, 0o600)
            print("Pricing config ready; dedicated scoped PAT retained; enabled=" + str(config["enabled"]))
            return
        if action == "disable":
            raise RuntimeError("pricing has not been configured")
        if conn.execute("SELECT count(*) FROM user_access_tokens WHERE user_id = ?", (user_id,)).fetchone()[0] >= 20:
            raise RuntimeError("administrator has reached the access-token limit")
        if conn.execute("SELECT 1 FROM user_access_tokens WHERE user_id = ? AND name = ?", (user_id, NAME)).fetchone():
            raise RuntimeError("a pricing PAT exists but its config is missing; revoke that PAT explicitly before reconfiguring")
        token = "nap_" + secrets.token_urlsafe(32)
        conn.execute("INSERT INTO user_access_tokens (user_id, name, token_hash, token_hint, scopes, expires_at, "
                     "last_used_at, last_used_ip, created_at) VALUES (?, ?, ?, ?, ?, 0, 0, '', ?)",
                     (user_id, NAME, hashlib.sha256(token.encode()).hexdigest(), token[-4:], json.dumps(SCOPES), int(time.time())))
        config = {"enabled": True, "api_base": "http://new-api:3000", "admin_user_id": user_id,
                  "admin_token": token, "source_url": "https://models.dev/api.json", "providers": PROVIDERS,
                  "aliases": {}, "exclude_models": []}
        json_write(path, config)
    print("Pricing config created (0600); dedicated PAT grants only option:read and option:write")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db")
    parser.add_argument("config")
    parser.add_argument("action", nargs="?", default="setup", choices=["setup", "enable", "disable"])
    args = parser.parse_args()
    try:
        configure(args.db, args.config, args.action)
    except Exception as exc:
        parser.exit(1, "pricing-config: " + type(exc).__name__ + ": " + str(exc) + "\n")
