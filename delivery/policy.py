# SPDX-License-Identifier: GPL-3.0-or-later
"""Read v2 policy and validate selected or whole-document scope without writes."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat

from .values import BOARD, PROFILE, QueryError, literal, path, text

MAX_POLICY_BYTES = 1024 * 1024
# Only bounded ASCII slugs, code-owned labels and small counters are emitted.
# 128 such diagnostics, even with 128-byte slugs, fit below 32 KiB.
MAX_BOARD_DIAGNOSTICS = 128
EFFECT_FIELDS = ("push", "deployment", "restart", "live_evaluation")
EFFECT_VALUES = {"operator-required", "forbidden", "disabled", "manual", "allowed"}
# Envelope keys every selected answer depends on. Other top-level keys are
# uninterpreted extension data, so their faults do not refuse a selected query.
GOVERNING_KEYS = frozenset({"policy_version", "boards", "defaults"})


def review_config(value: object) -> dict:
    if not isinstance(value, dict) or set(value) != {"required", "allowed_profiles"}:
        raise QueryError("review_policy_invalid")
    required, profiles = value["required"], value["allowed_profiles"]
    if type(required) is not bool or not isinstance(profiles, list) or len(profiles) > 32:
        raise QueryError("review_policy_invalid")
    if any(not literal(p, PROFILE) for p in profiles) or len(set(profiles)) != len(profiles):
        raise QueryError("review_policy_invalid")
    if bool(profiles) != required:
        raise QueryError("review_policy_invalid")
    return {"required": required, "allowed_profiles": list(profiles)}


def full_ref(value: object) -> str:
    value = text(value, 256)
    forbidden = ("..", "@{", "//", "\\", " ", "~", "^", ":", "?", "*", "[")
    if not value or not value.startswith("refs/") or any(p in value for p in forbidden):
        raise QueryError("integration_target_ref_invalid")
    if any(not p or p.startswith(".") or p.endswith((".", ".lock")) for p in value.split("/")):
        raise QueryError("integration_target_ref_invalid")
    return value


def ssh_config(value: object) -> dict:
    if not isinstance(value, dict):
        raise QueryError("ssh_invalid")
    host, user, port = text(value.get("host"), 253), text(value.get("user"), 64), value.get("port", 22)
    if (not host or not user or host.startswith("-") or user.startswith("-")
            or any(c.isspace() for c in host + user)):
        raise QueryError("ssh_invalid")
    if type(port) is not int or not 1 <= port <= 65535:
        raise QueryError("ssh_invalid")
    return {"host": host, "user": user, "port": port}


def board_config(config: object) -> dict:
    if not isinstance(config, dict) or config.get("mode") not in ("git", "none", "unconfigured"):
        raise QueryError("board_policy_invalid")
    # Omitted is reported as null (unknown), never as true; explicit null is invalid.
    if "local_target_integration" in config and type(config["local_target_integration"]) is not bool:
        raise QueryError("local_target_integration_invalid")
    result = {"mode": config["mode"]}
    if config["mode"] != "git":
        return result
    if config.get("transport") not in ("local", "ssh") or not path(config.get("repository")):
        raise QueryError("source_policy_invalid")
    result.update(transport=config["transport"], repository=config["repository"],
                  integration_target_ref=full_ref(config.get("integration_target_ref")),
                  local_target_integration=config.get("local_target_integration"), review=review_config(config.get("review")))
    if config["transport"] == "ssh":
        result["ssh"] = ssh_config(config.get("ssh"))
    return result


def effect_view(config: dict, defaults: object) -> dict:
    """Only known categorical restrictions; commands/free prose never escape."""
    defaults = defaults if isinstance(defaults, dict) else {}
    result = {}
    for key in EFFECT_FIELDS:
        value = config.get(key, defaults.get(key))
        result[key] = value if isinstance(value, str) and value in EFFECT_VALUES else "unknown"
    return result


def policy_file(home: Path) -> Path:
    filename = home / "kanban" / "delivery-policy.json"
    if filename.resolve() != filename:
        raise QueryError("policy_path_fence")
    return filename


def read_bytes(filename: Path) -> bytes:
    # Nonblocking open lets us reject a FIFO without waiting for a writer.
    descriptor = os.open(filename, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise QueryError("policy_not_regular")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(MAX_POLICY_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(raw) > MAX_POLICY_BYTES:
        raise QueryError("policy_size_limit")
    return raw


def unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise QueryError("policy_duplicate_key")
        result[key] = value
    return result


class Decoded(dict):
    """A decoded JSON object that remembers which of its own keys repeated."""
    __slots__ = ("duplicates",)


def recording_object(pairs: list[tuple[str, object]]) -> Decoded:
    # Keys arrive already unescaped, so "\u0070roject" repeats "project".
    result, duplicates = Decoded(), set()
    for key, value in pairs:
        if key in result:
            duplicates.add(key)
        result[key] = value
    result.duplicates = frozenset(duplicates)
    return result


def ambiguous(value: object) -> bool:
    """Whether any object in this decoded subtree repeated a key (iterative: no depth limit)."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, Decoded):
            if item.duplicates:
                return True
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def reject_non_json_number(_: str) -> None:
    raise QueryError("policy_malformed")


def strict_json(raw: bytes | str):
    return json.loads(raw, object_pairs_hook=unique_object, parse_constant=reject_non_json_number)


def load_document(filename: Path, *, strict: bool = False) -> dict:
    try:
        raw = read_bytes(filename)
    except FileNotFoundError:
        raise QueryError("policy_missing") from None
    return decode_document(raw, strict=strict)


def decode_document(raw: bytes | str, *, strict: bool) -> dict:
    try:
        if strict:
            policy = strict_json(raw)
        else:
            # Same stdlib decoder; duplicates are recorded for scoped refusal.
            policy = json.loads(raw, object_pairs_hook=recording_object)
    except QueryError:
        raise
    except RecursionError:
        raise QueryError("policy_nesting_limit") from None
    except (ValueError, UnicodeError):
        raise QueryError("policy_malformed") from None
    # Strict decoding has already refused every duplicate.
    if isinstance(policy, Decoded) and policy.duplicates & GOVERNING_KEYS:
        raise QueryError("policy_duplicate_key")
    if not isinstance(policy, dict) or type(policy.get("policy_version")) is not int or policy["policy_version"] != 2:
        raise QueryError("policy_version_invalid")
    if not isinstance(policy.get("boards"), dict):
        raise QueryError("policy_boards_invalid")
    return policy


def load(filename: Path, board: str) -> dict:
    """Answer for one board; ambiguity only in other boards' entries cannot affect it."""
    policy = load_document(filename)
    boards = policy["boards"]
    if board in boards.duplicates or ambiguous(boards.get(board)) or ambiguous(policy.get("defaults")):
        raise QueryError("policy_duplicate_key")
    if board not in boards:
        return {"state": "unconfigured", "diagnostics": ["board_policy_missing"]}
    selected = board_config(boards[board])
    selected["effects"] = effect_view(boards[board], policy.get("defaults"))
    state = {"git": "valid", "none": "not_applicable", "unconfigured": "unconfigured"}[selected["mode"]]
    return {"state": state, "policy_version": 2, "config": selected, "diagnostics": []}


def validation_result(state: str, diagnostics: list[dict], *, checked: int | None = None,
                      omitted: int = 0) -> dict:
    return {"ok": state == "valid", "schema_version": 1, "state": state,
            "authority": "observation_only", "effect_clearance": "not_established",
            "boards_checked": checked, "diagnostics": diagnostics, "omitted_diagnostics": omitted}


def validation_failure(state: str, location: str, code: str) -> dict:
    return validation_result(state, [{"location": location, "code": code}])


def board_diagnostic(index: int, board: str, config: object) -> dict | None:
    location = f"boards[{index}]"
    if not literal(board, BOARD):
        return {"location": location, "code": "board_key_invalid"}
    try:
        board_config(config)
    except QueryError as exc:
        return {"location": location, "board": board, "code": str(exc)}
    return None


def validate(home: Path) -> dict:
    try:
        boards = load_document(policy_file(home), strict=True)["boards"]
    except OSError:
        return validation_failure("invalid", "document", "policy_unreadable")
    except QueryError as exc:
        code = str(exc)
        state = {"policy_missing": "missing", "policy_path_fence": "refused"}.get(code, "invalid")
        return validation_failure(state, "boards" if code == "policy_boards_invalid" else "document", code)
    return validate_boards(boards)


def validate_boards(boards: dict) -> dict:
    diagnostics = []
    omitted = 0
    for index, (board, config) in enumerate(boards.items(), 1):
        diagnostic = board_diagnostic(index, board, config)
        if diagnostic is not None:
            if len(diagnostics) < MAX_BOARD_DIAGNOSTICS:
                diagnostics.append(diagnostic)
            else:
                omitted += 1
    return validation_result("invalid" if diagnostics else "valid", diagnostics,
                             checked=len(boards), omitted=omitted)
