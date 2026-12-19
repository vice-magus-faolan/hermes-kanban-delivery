# SPDX-License-Identifier: GPL-3.0-or-later
"""One application path for CLI and model queries."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3

from . import context, policy, store
from .values import QueryError

OPERATIONS = {"delivery_policy_check": {"board"}, "delivery_context": {"board", "task_id"}}
RESPONSE_LIMIT = 32768


def encoded_size(result: dict) -> int:
    return len(json.dumps(result, ensure_ascii=False).encode("utf-8"))


def bounded(result: dict) -> dict:
    """Keep the response cap; optional session evidence never displaces a verdict that fits without it."""
    if encoded_size(result) > RESPONSE_LIMIT:
        result.get("context", {}).get("review", {}).pop("session", None)
        if encoded_size(result) > RESPONSE_LIMIT:
            raise QueryError("response_limit")
    return result


class Queries:
    def __init__(self, native_context):
        from hermes_constants import get_hermes_home
        self.native_context = native_context
        self.profile_home = get_hermes_home().resolve()

    def query(self, name: str, params: object) -> dict:
        try:
            return bounded(self._query(name, params))
        except QueryError as exc:
            return {"ok": False, "error": str(exc)}
        except (OSError, sqlite3.Error):
            return {"ok": False, "error": "native_store_unavailable"}
        except Exception:
            # A malformed/unexpected native shape is not approval or a traceback.
            return {"ok": False, "error": "query_unavailable"}

    def _query(self, name: str, params: object) -> dict:
        if name not in OPERATIONS or not isinstance(params, dict) or not set(params) <= OPERATIONS[name]:
            raise QueryError("invalid_arguments")
        allowed = self.native_context.get_config("allowed_boards", None)
        home, board, task_id, run_id = store.selection(params, self.profile_home, allowed)
        if name == "delivery_context" and task_id is None:
            raise QueryError("task_required")
        filename = store.database_path(home, board)
        # Validate worker pins before disclosing policy, even for policy-only calls.
        if run_id is not None:
            with store.snapshot(filename) as conn:
                store.worker_check(conn, task_id, run_id)
        selected_policy = read_policy(home, board)
        result = {"ok": True, "schema_version": 1, "board": board, "policy": selected_policy,
                  "authority": "observation_only", "effect_clearance": "not_established"}
        if name == "delivery_context":
            result["task_id"] = task_id
            result["context"] = read_context(filename, task_id, run_id, selected_policy)
        return result

    def tool(self, name: str):
        def handler(args: dict, **kwargs) -> str:
            return json.dumps(self.query(name, args), sort_keys=True, ensure_ascii=False)
        return handler

    def validate_policy(self, *, profile_override: bool) -> dict:
        try:
            home = self.operator_home(profile_override)
        except QueryError as exc:
            return policy.validation_failure("refused", "access", str(exc))
        except Exception:
            return policy.validation_failure("unavailable", "access", "policy_validation_unavailable")
        try:
            return policy.validate(home)
        except Exception:
            return policy.validation_failure("unavailable", "document", "policy_validation_unavailable")

    def sync_policy(self, *, profile_override: bool, apply: bool) -> dict:
        from . import policy_sync

        try:
            home = self.operator_home(profile_override)
            from hermes_cli.kanban_db import kanban_home

            if kanban_home().resolve() != home:
                raise QueryError("store_fence")
        except QueryError as exc:
            return policy_sync.failure("refused", str(exc))
        except Exception:
            return policy_sync.failure("refused", "policy_access_unavailable")
        return policy_sync.run(home, apply=apply)

    def operator_home(self, profile_override: bool) -> Path:
        from agent.delegation_context import KANBAN_ENV_KEYS, is_dispatcher_owned_worker_context
        from hermes_cli.managed_scope import get_managed_dir

        pins = (*store.PINS, *KANBAN_ENV_KEYS, "HERMES_KANBAN_BOARD")
        if (any(key in os.environ for key in pins) or os.environ.get("HERMES_SESSION_SOURCE") == "kanban"
                or not is_dispatcher_owned_worker_context()):
            raise QueryError("worker_policy_fence")
        if profile_override:
            raise QueryError("profile_fence")
        home = store.shared_home(self.profile_home)
        if os.environ.get("HERMES_CONFIG_BACKEND", "").strip().lower() not in ("", "file"):
            raise QueryError("profile_config_fence")
        # Native settings are keyed by the loaded instance, not its manifest name.
        plugin_id = getattr(self.native_context, "plugin_id", None)
        if not isinstance(plugin_id, str) or not plugin_id:
            raise QueryError("profile_config_fence")
        managed = get_managed_dir()
        roots = (self.profile_home,) if managed is None else (self.profile_home, managed)
        if any(board_setting_present(root / "config.yaml", plugin_id) for root in roots):
            raise QueryError("profile_board_fence")
        return home


def read_profile_config(filename: Path) -> object:
    from hermes_yaml import safe_load

    # The native settings getter can ensure homes and back up config on a cold
    # read. Validation needs only a bounded parse, not that configuration lifecycle.
    try:
        return safe_load(policy.read_bytes(filename))
    except FileNotFoundError:
        return None
    except QueryError:
        raise QueryError("profile_config_fence") from None


def board_setting_present(filename: Path, plugin_id: str) -> bool:
    """Detect any allowlist key (even null) without merging or applying settings."""
    entry = read_profile_config(filename)
    if entry is None:
        return False
    for key in ("plugins", "entries", plugin_id):
        if not isinstance(entry, dict):
            raise QueryError("profile_config_fence")
        if key not in entry:
            return False
        entry = entry[key]
    if not isinstance(entry, dict):
        raise QueryError("profile_config_fence")
    for key in ("settings", "config"):
        settings = entry.get(key)
        if settings is not None and not isinstance(settings, dict):
            raise QueryError("profile_config_fence")
        if settings is not None and "allowed_boards" in settings:
            return True
    return False


def read_policy(home: Path, board: str) -> dict:
    try:
        return policy.load(policy.policy_file(home), board)
    except OSError:
        return {"state": "invalid", "diagnostics": ["policy_unreadable"]}
    except QueryError as exc:
        code = str(exc)
        if code == "policy_path_fence":
            raise
        return {"state": "missing" if code == "policy_missing" else "invalid", "diagnostics": [code]}


def read_context(filename: Path, task_id: str, run_id: int | None, selected_policy: dict) -> dict:
    with store.snapshot(filename) as conn:
        store.check_schema(conn, store.CONTEXT_SCHEMA)
        store.worker_check(conn, task_id, run_id)
        task = store.task_row(conn, task_id)
        try:
            runs, events = store.history(conn, task_id)
        except QueryError as exc:
            return {"phase": "unknown", "artifact": None, "review": {"state": "unknown"},
                    "diagnostics": [str(exc)]}
        view = context.project(task, runs, events, selected_policy)
        review = view["review"]
        if review["state"] == "recorded":
            # Same snapshot; only the verdict run's own admission can bind its session.
            verdict, = (run for run in runs if run["id"] == review["run_id"])
            review["session"] = context.session_fact(
                verdict["metadata"], store.admissions(conn, task_id, verdict["id"]))
        return view
