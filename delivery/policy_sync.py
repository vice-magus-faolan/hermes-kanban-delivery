# SPDX-License-Identifier: GPL-3.0-or-later
"""Operator-only planning and additive replacement of the shared v2 policy."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import uuid

from . import policy
from .values import BOARD, QueryError, literal, text

MAX_BOARD_CHILDREN = 512
MAX_METADATA_BYTES = 64 * 1024
MAX_PROPOSALS = 128
MAX_REPLY_BYTES = 32 * 1024
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
JSON_SPACE = re.compile(r"[ \t\r\n]*")


def failure(state: str, code: str) -> dict:
    return {"ok": False, "schema_version": 1, "state": state, "error": code}


@contextmanager
def directory(path: Path | str, parent: int | None = None):
    fd = os.open(path, DIRECTORY_FLAGS, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def stamp(info: os.stat_result) -> tuple:
    # Ignore atime: the reads themselves may change it.
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
            info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def read_regular(parent: int, name: str, limit: int, *, protect: bool = False) -> tuple[bytes, os.stat_result]:
    """Read a bounded, single-link file without ever opening a nonregular path."""
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if stat.S_ISLNK(info.st_mode):
        raise QueryError("policy_path_fence")
    if not stat.S_ISREG(info.st_mode):
        raise QueryError("policy_not_regular")
    if info.st_nlink != 1:
        raise QueryError("policy_path_fence")
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(descriptor, "rb") as stream:
            if stamp(os.fstat(descriptor)) != stamp(info):
                raise QueryError("policy_stale")
            if protect:
                require_replaceable(descriptor, info)
            raw = stream.read(limit + 1)
            if stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)) != stamp(info):
                raise QueryError("policy_stale")
    except FileNotFoundError:
        raise QueryError("policy_stale") from None
    if len(raw) > limit:
        raise QueryError("policy_size_limit")
    return raw, info


def require_replaceable(fd: int, info: os.stat_result) -> None:
    if info.st_uid != os.geteuid() or info.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX) or os.listxattr(fd):
        raise QueryError("policy_protection_unsupported")


def read_source(parent: int, name: str, *, protect: bool) -> tuple[bytes, os.stat_result]:
    try:
        return read_regular(parent, name, policy.MAX_POLICY_BYTES, protect=protect)
    except FileNotFoundError:
        raise QueryError("policy_missing") from None
    except OSError:
        raise QueryError("policy_unreadable") from None


def read_board_mode(board: int, slug: str, default: str) -> tuple[bool, str | None]:
    """Return whether the native identity marker exists, and None for archived."""
    try:
        raw, _ = read_regular(board, "board.json", MAX_METADATA_BYTES)
    except FileNotFoundError:
        return False, None
    except QueryError as exc:
        code = "inventory_metadata_limit" if str(exc) == "policy_size_limit" else "inventory_invalid"
        raise QueryError(code) from None
    meta = policy.strict_json(raw.decode("utf-8-sig"))
    if not isinstance(meta, dict) or meta.get("slug") != slug or type(meta.get("archived")) is not bool:
        raise QueryError("inventory_invalid")
    workspace = meta.get("default_workdir")
    if "default_workdir" not in meta:
        raise QueryError("inventory_invalid")
    if workspace is not None:
        if not text(workspace, MAX_METADATA_BYTES) or not workspace.strip():
            raise QueryError("inventory_invalid")
        workspace.encode("utf-8")  # reject non-Unicode surrogate escapes
    if meta["archived"]:
        if slug == default:
            raise QueryError("inventory_invalid")
        return True, None
    return True, "unconfigured" if workspace is not None and slug != default else "none"


def scan_boards(root: int, default: str) -> dict[str, str | None]:
    result: dict[str, str | None] = {default: "none"}
    with os.scandir(root) as entries:
        for index, entry in enumerate(entries, 1):
            if index > MAX_BOARD_CHILDREN:
                raise QueryError("inventory_limit")
            if entry.is_symlink():
                raise QueryError("inventory_invalid")
            slug = entry.name
            if slug == "_archived" or not entry.is_dir(follow_symlinks=False):
                continue
            # All supported native versions use this literal subset (1–64).
            if not literal(slug, BOARD) or len(slug) > 64:
                raise QueryError("inventory_invalid")
            with directory(slug, root) as board:
                exists, mode = read_board_mode(board, slug, default)
            if exists:
                result[slug] = mode
    return result


def scan_inventory(parent: int) -> dict[str, str | None]:
    from hermes_cli.kanban_db import DEFAULT_BOARD

    try:
        root = os.open("boards", DIRECTORY_FLAGS, dir_fd=parent)
    except FileNotFoundError:
        # The default identity is native even before the first board is created.
        return {DEFAULT_BOARD: "none"}
    try:
        before = stamp(os.fstat(root))
        result = scan_boards(root, DEFAULT_BOARD)
        if stamp(os.stat("boards", dir_fd=parent, follow_symlinks=False)) != before:
            raise QueryError("inventory_invalid")
        return result
    finally:
        os.close(root)


def inventory(parent: int) -> dict[str, str | None]:
    # Native list_boards/read_board_metadata can normalize directory names or
    # substitute defaults for bad metadata. Neither is safe on a write path.
    try:
        return scan_inventory(parent)
    except (OSError, ValueError, RecursionError) as exc:
        if isinstance(exc, QueryError) and str(exc).startswith("inventory_"):
            raise
        raise QueryError("inventory_invalid") from None


def additions_for(boards: dict, native: dict[str, str | None]) -> dict[str, dict]:
    from hermes_cli.kanban_db import DEFAULT_BOARD

    additions = {}
    for slug, mode in sorted(native.items()):
        if mode is None or slug in boards:
            continue
        entry = {"mode": mode}
        if slug == DEFAULT_BOARD:
            entry.update(role="general-inbox-triage-lightweight-coordination",
                         advisory="non-moving: triage and coordination only; no task rerouting")
        additions[slug] = entry
    return additions


def report(state: str, native: dict[str, str | None], additions: dict[str, dict]) -> dict:
    proposals = [{"board": slug, "mode": entry["mode"]} for slug, entry in additions.items()][:MAX_PROPOSALS]
    archived = sum(mode is None for mode in native.values())
    return {"ok": True, "schema_version": 1, "state": state, "boards_scanned": len(native),
            "registered": len(native) - archived - len(additions), "archived": archived,
            "missing": len(additions), "omitted": len(additions) - len(proposals), "proposals": proposals}


def checked_document(source: str) -> dict:
    doc = policy.decode_document(source, strict=True)
    if not policy.validate_boards(doc["boards"])["ok"]:
        raise QueryError("policy_invalid")
    return doc


def boards_end(source: str) -> int:
    """Find the end of a validated top-level boards object using the JSON parser."""
    decode = json.JSONDecoder().raw_decode

    def skip(index: int) -> int:
        space = JSON_SPACE.match(source, index)
        assert space is not None  # zero or more whitespace, within a valid document
        return space.end()

    index = skip(0) + 1  # root '{'
    while True:
        key, end = decode(source, skip(index))
        _, end = decode(source, skip(skip(end) + 1))  # colon, then value
        if key == "boards":
            return end - 1  # closing '}'
        index = skip(end) + 1  # comma


def candidate(source: str, boards: dict, additions: dict[str, dict]) -> bytes:
    # Do not reserialize existing fields: extension numbers, escaping and
    # operator formatting must survive byte-for-byte, not just as Python values.
    index = len(source[:boards_end(source)].rstrip(" \t\r\n"))
    entries = "\n".join("  " + line for line in json.dumps(additions, indent=2).splitlines()[1:-1])
    updated = source[:index] + ("," if boards else "") + "\n" + entries + source[index:]
    raw = updated.encode("utf-8")
    if len(raw) > policy.MAX_POLICY_BYTES:
        raise QueryError("policy_candidate_size_limit")
    checked_document(updated)
    return raw


def lock_for_apply(parent: int) -> None:
    # Lock the stable directory, not the inode we will replace. No lock file
    # is created, even for an unchanged apply or a contention refusal.
    try:
        fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise QueryError("policy_sync_busy") from None


def check_current(filename: Path, parent: int, source: tuple[bytes, os.stat_result], native: dict) -> None:
    try:
        # Check the inventory first and the policy again immediately before
        # publication. This is not compare-and-swap against external writers.
        if inventory(parent) != native or not os.path.samestat(os.fstat(parent), filename.parent.lstat()):
            raise QueryError("policy_stale")
        raw, info = read_source(parent, filename.name, protect=True)
        if raw != source[0] or stamp(info) != stamp(source[1]):
            raise QueryError("policy_stale")
    except (QueryError, OSError):
        raise QueryError("policy_stale") from None


def stage_file(fd: int, data: bytes, original: os.stat_result) -> None:
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        if os.fstat(fd).st_gid != original.st_gid:
            os.fchown(fd, -1, original.st_gid)
        os.fchmod(fd, stat.S_IMODE(original.st_mode))
        require_replaceable(fd, os.fstat(fd))
        os.fsync(fd)


def publish(filename: Path, parent: int, source: tuple[bytes, os.stat_result], native: dict, data: bytes) -> bool:
    """Return whether the committed directory entry was synced to storage."""
    name = f".delivery-policy-sync-{uuid.uuid4().hex}.tmp"
    try:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        try:
            stage_file(fd, data, source[1])
            check_current(filename, parent, source, native)
            os.replace(name, filename.name, src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            try:
                os.unlink(name, dir_fd=parent)
            except OSError:
                raise QueryError("policy_stage_cleanup_failed") from None
            raise
    except OSError:
        raise QueryError("policy_write_failed") from None
    try:
        os.fsync(parent)
    except OSError:
        return False  # replacement already took effect
    return True


def synchronize(filename: Path, parent: int, *, apply: bool) -> dict:
    if apply:
        lock_for_apply(parent)
    source = read_source(parent, filename.name, protect=apply)
    original = source[0].decode("utf-8")
    boards = checked_document(original)["boards"]
    native = inventory(parent)
    additions = additions_for(boards, native)
    if not additions:
        return report("unchanged" if apply else "preview", native, additions)
    data = candidate(original, boards, additions)
    reply = report("applied" if apply else "preview", native, additions)
    if apply:
        reply["warning"] = "policy_directory_sync_failed"
    if len(json.dumps(reply, sort_keys=True, ensure_ascii=False).encode("utf-8")) + 1 > MAX_REPLY_BYTES:
        raise QueryError("response_limit")
    if apply and publish(filename, parent, source, native, data):
        del reply["warning"]
    return reply


def run(home: Path, *, apply: bool) -> dict:
    try:
        filename = policy.policy_file(home)
        with directory(filename.parent) as parent:
            return synchronize(filename, parent, apply=apply)
    except FileNotFoundError:
        return failure("failed", "policy_missing")
    except QueryError as exc:
        return failure("failed", str(exc))
    except UnicodeError:
        return failure("failed", "policy_encoding_unsupported")
    except Exception:
        return failure("failed", "policy_sync_unavailable")
