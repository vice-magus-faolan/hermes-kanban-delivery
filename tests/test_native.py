# SPDX-License-Identifier: GPL-3.0-or-later
"""Real stock producers and registered public query ingress, not canned snapshots."""
from __future__ import annotations

import argparse
import contextvars
from contextlib import closing, redirect_stderr, redirect_stdout
import errno
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
from unittest.mock import patch
import warnings

import pytest
from hermes_cli.kanban_db_connect import connect
from hermes_cli.sqlite_safe_read import connect_tracked, has_live_connection

ROOT = Path(__file__).resolve().parents[1]
FIRST_USE_TARGETS = {"v0.23.6", "v1.0.7", "v1.0.8"}
SHA = "a" * 40
OTHER = "b" * 40
AUDIT: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar("query_audit", default=None)
VALIDATION_READS = contextvars.ContextVar("validation_reads", default=None)
SYNC_ACCESS = contextvars.ContextVar("sync_access", default=None)
SYNC_OPEN_PARENT = contextvars.ContextVar("sync_open_parent", default=None)


def sync_access_path(path, parent_fd):
    if path is None:  # scandir()/listdir() default to the working directory
        return Path.cwd()
    if isinstance(path, int):
        return Path(os.readlink(f"/proc/self/fd/{path}"))
    target = Path(os.fsdecode(path))
    if parent_fd is not None and not target.is_absolute():
        target = Path(os.readlink(f"/proc/self/fd/{parent_fd}")) / target
    return Path(os.path.abspath(target))


def record_sync_access(event, path, policy_file, observed):
    if event == "open" and isinstance(path, int):
        return  # fdopen wraps an existing descriptor; it does not open a path.
    try:
        target = sync_access_path(path, SYNC_OPEN_PARENT.get() if event == "open" else None)
    except OSError:
        observed.append((event, "unattributed"))
        return
    kanban = policy_file.parent
    boards = kanban / "boards"
    if target in {kanban, policy_file} or target.is_relative_to(boards):
        observed.append((event, target.relative_to(kanban).as_posix()))
    elif target.name in {policy_file.name, boards.name, "board.json"}:
        # Keep unexpected policy/inventory attempts (e.g. through a wrong root).
        observed.append((event, f"unexpected:{target.name}"))


def audit(event, args):
    access = SYNC_ACCESS.get()
    if access is not None:
        policy_file, observed = access
        if event == "sqlite3.connect":
            observed.append(event)
        elif event in {"open", "os.scandir", "os.listdir"}:
            record_sync_access(event, args[0], policy_file, observed)
    reads = VALIDATION_READS.get()
    if reads is not None:
        policy_file, observed = reads
        if event == "sqlite3.connect" or event == "open" and args[0] == policy_file:
            observed.append(event)
    attempted = AUDIT.get()
    if attempted is None:
        return
    effect = event in {"subprocess.Popen", "os.system", "socket.connect", "socket.bind", "os.mkdir",
                       "os.remove", "os.rename", "os.rmdir", "os.chmod", "os.symlink"}
    if event == "open":
        effect = bool(args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
    if event == "sqlite3.connect":
        effect = "mode=ro" not in str(args[0])
    if effect:
        attempted.append(event)
        raise AssertionError("query attempted effect: " + event)


sys.addaudithook(audit)


def cli(*args, check=True):
    completed = subprocess.run([sys.executable, "-m", "hermes_cli.main", *args],
                               text=True, capture_output=True, timeout=45)
    if check:
        assert completed.returncode == 0, completed.stdout + completed.stderr
    return completed


def delivery_output(*args, status, manager=None, global_flags=()):
    """Use the installed parser and handler for cases that don't need a new process."""
    if manager is None:
        result = cli(*global_flags, "delivery", *args, check=False)
        assert result.returncode == status, result.stdout + result.stderr
        return result.stdout, result.stderr

    assert not global_flags  # Hermes itself handles profile selection.
    command = manager._cli_commands["delivery"]
    parser = argparse.ArgumentParser()
    command["setup_fn"](parser)
    out, err = StringIO(), StringIO()
    code = 0
    with redirect_stdout(out), redirect_stderr(err):
        try:
            command["handler_fn"](parser.parse_args(args))
        except SystemExit as exc:
            code = exc.code
    assert code == status, out.getvalue() + err.getvalue()
    return out.getvalue(), err.getvalue()


@pytest.fixture(scope="session")
def installed(tmp_path_factory):
    home = tmp_path_factory.mktemp("installed")
    admitted = Path("/opt/fixture/home")
    source = admitted / "plugins" / "kanban-delivery"
    pinned_install = os.environ.get("DELIVERY_EXPECTED_HERMES") in FIRST_USE_TARGETS
    plugin = home / "plugins" / "kanban-delivery"
    # Do not carry Git internals or bytecode generated during online admission
    # into the offline process. The pin's native provenance record is separate.
    ignore = shutil.ignore_patterns(".git", "__pycache__") if pinned_install else None
    shutil.copytree(source, plugin, ignore=ignore)
    # A stale image must not test new code using an earlier admission result.
    expected = {"plugin.yaml", "__init__.py", *(str(p.relative_to(ROOT)) for p in (ROOT / "delivery").glob("*.py"))}
    actual = {str(p.relative_to(plugin)) for p in plugin.rglob("*") if p.is_file()}
    assert actual == expected
    for filename in expected:
        assert (plugin / filename).read_bytes() == (ROOT / filename).read_bytes(), filename
    previous = dict(os.environ)
    try:
        os.environ.update(HERMES_HOME=str(home), HERMES_KANBAN_HOME=str(home))
        shutil.copyfile(admitted / "config.yaml", home / "config.yaml")
        if pinned_install:
            # Carry the fresh install's provenance into the offline container.
            record = source.parent / ".install-metadata.json"
            shutil.copyfile(record, home / "plugins" / record.name)
        status = cli("plugins", "list")
        assert "kanban-delivery" in status.stdout
        yield home
    finally:
        os.environ.clear()
        os.environ.update(previous)


def git_policy(transport="local"):
    value = {"mode": "git", "transport": transport, "repository": "/synthetic/repository",
             "integration_target_ref": "refs/heads/main", "local_target_integration": False,
             "review": {"required": True, "allowed_profiles": ["reviewer"]},
             "verify_command": "PRIVATE_COMMAND_CANARY", "push": "operator-required"}
    if transport == "ssh":
        value["ssh"] = {"host": "example.invalid", "user": "synthetic", "port": 2222}
    return value


class Native:
    def __init__(self, home, manager):
        from hermes_cli import kanban_db as kb
        self.home, self.manager, self.kb = home, manager, kb
        self.board = "project"
        kb.create_board(self.board)
        self.conn = connect(board=self.board)
        # Never force WAL around the native runtime's safety decision.
        assert self.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        self.task = kb.create_task(self.conn, title="PRIVATE_TITLE_CANARY", body="PRIVATE_BODY_CANARY",
                                   assignee="builder", workspace_kind="dir", workspace_path="/synthetic/lane",
                                   board=self.board)
        kb.add_comment(self.conn, self.task, author="builder", body="PRIVATE_COMMENT_CANARY")
        self.foreign = kb.create_task(self.conn, title="PRIVATE_FOREIGN_TASK_CANARY", assignee="outsider",
                                      workspace_kind="dir", workspace_path="/synthetic/foreign", board=self.board)
        kb.add_comment(self.conn, self.foreign, author="outsider", body="PRIVATE_FOREIGN_HISTORY_CANARY")
        self.write_policy(git_policy())

    def write_policy(self, config, extra=None):
        boards = {self.board: config, "foreign": {"PRIVATE_FOREIGN_CANARY": "PRIVATE_FOREIGN_CANARY"}}
        if extra:
            boards.update(extra)
        self.policy = self.home / "kanban" / "delivery-policy.json"
        self.policy.write_text(json.dumps({"policy_version": 2, "boards": boards}))

    def claim(self, review=False):
        fn = self.kb.claim_review_task if review else self.kb.claim_task
        task = fn(self.conn, self.task)
        assert task is not None
        self.run = task.current_run_id
        return self.run

    def handoff(self, metadata=None, reviewer="reviewer"):
        metadata = {"commit": SHA, "private": "PRIVATE_METADATA_CANARY"} if metadata is None else metadata
        assert self.kb.request_review(self.conn, self.task, summary="Synthetic handoff", metadata=metadata,
                                      reviewer=reviewer, expected_run_id=self.run)

    def complete(self, metadata=None):
        metadata = {"approved": True, "review_outcome": "approved", "reviewed_commit": SHA} if metadata is None else metadata
        assert self.kb.complete_task(self.conn, self.task, summary="Synthetic completion", metadata=metadata,
                                     expected_run_id=self.run)

    def query(self, name="delivery_context", **args):
        from tools.registry import registry
        params = {"board": self.board}
        if name == "delivery_context":
            params["task_id"] = self.task
        params.update(args)
        raw = registry.dispatch(name, params, scope=self.manager.scope_key)
        result = json.loads(raw)
        assert "PRIVATE_" not in raw, raw
        assert len(raw.encode()) < 32768
        return result

    def public_cli(self, status=0):
        out, err = delivery_output("context", "--board", self.board, "--task-id", self.task,
                                   manager=self.manager, status=status)
        assert "PRIVATE_" not in out + err
        return json.loads(out)


@pytest.fixture
def native(tmp_path, monkeypatch, installed):
    from hermes_cli.plugins import PluginManager
    home = tmp_path / "home"
    shutil.copytree(installed, home)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    for key in ("HERMES_PROFILE", "HERMES_PROFILE_NAME", "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID",
                "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(key, raising=False)
    manager = PluginManager()
    manager.discover_and_load()
    instance = Native(home, manager)
    yield instance
    instance.conn.close()
    manager.unload()


@pytest.fixture
def stable_profile(native):
    # Stock 1.0.7 and 1.0.8 drop the fresh-file digest from the cache key after two
    # seconds. Crossing that boundary re-enters Hermes' config backup code
    # even for identical bytes. Keep digest checking active for the audit.
    # No plugin query is primed and the audit still rejects every mkdir.
    if os.environ["DELIVERY_EXPECTED_HERMES"] in {"v1.0.7", "v1.0.8"}:
        from hermes_cli.config import load_config
        config = native.home / "config.yaml"
        stamp = config.stat().st_ctime + 3600
        os.utime(config, (stamp, stamp))
        load_config()


def pin(native, monkeypatch, actor):
    monkeypatch.setenv("HERMES_KANBAN_TASK", native.task)
    monkeypatch.setenv("HERMES_KANBAN_BOARD", native.board)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(native.home / "kanban" / "boards" / native.board / "kanban.db"))
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(native.run))
    monkeypatch.setenv("HERMES_PROFILE_NAME", actor)


def test_native_safe_wal_runtime(native, capsys):
    from hermes_cli.sqlite_runtime import is_sqlite_wal_reset_vulnerable

    assert not is_sqlite_wal_reset_vulnerable(sqlite3.sqlite_version_info)
    assert os.getuid() == 65532
    assert native.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    with capsys.disabled():
        print(f"\nNative runtime: Python {sys.version.split()[0]}, SQLite {sqlite3.sqlite_version}, "
              f"executable={sys.executable}, uid={os.getuid()}, journal=wal")


def test_manifest_admits_only_the_tested_lines():
    """Judge the real manifest with the running release's own requires_hermes gate."""
    from hermes_cli.plugins_manifest import requires_hermes_error, running_hermes_version, version_satisfies
    from hermes_yaml import safe_load

    manifest = safe_load((ROOT / "plugin.yaml").read_text())
    assert requires_hermes_error(manifest) is None
    assert f"v{running_hermes_version()}" == os.environ["DELIVERY_EXPECTED_HERMES"]
    spec = manifest["requires_hermes"]
    for tested in ("0.22.2", "0.22.5", "0.23.1", "0.23.3", "0.23.6", "1.0.7", "1.0.8"):
        assert version_satisfies(spec, tested), tested
    # No 0.24 or later 0.x release exists; the gate cannot express a union of ranges.
    for untested in ("0.22.1", "1.0.0", "1.0.6", "1.0.9", "1.1.0", "2.0.0"):
        assert not version_satisfies(spec, untested), untested


@pytest.mark.skipif(os.environ.get("DELIVERY_EXPECTED_HERMES") not in FIRST_USE_TARGETS,
                    reason="pinned native first use is verified on stock v0.23.6, v1.0.7 and v1.0.8")
def test_pinned_install_answers_first_queries(native, capsys):
    assert os.getuid() == 65532
    revision = Path("/opt/fixture/revision").read_text().strip()
    record = json.loads((native.home / "plugins" / ".install-metadata.json").read_text())["kanban-delivery"]
    assert len(revision) == 40 and record["revision"] == revision and record["pinned"] is True
    listing = json.loads(cli("plugins", "list", "--enabled", "--json").stdout)
    plugin, = [entry for entry in listing if entry["name"] == "kanban-delivery"]
    assert plugin["status"] == "enabled" and plugin["source"] == f"git pinned@{revision[:8]}"

    with closing(native.conn) as conn:
        run_id = native.claim()
        filename = Path(conn.execute("PRAGMA database_list").fetchone()[2])
        committed = tuple(conn.iterdump())
    policy_bytes = native.policy.read_bytes()

    raw_policy = cli("delivery", "policy-check", "--board", native.board).stdout
    raw_context = cli("delivery", "context", "--board", native.board, "--task-id", native.task).stdout
    assert "PRIVATE_" not in raw_policy + raw_context
    policy, context = json.loads(raw_policy), json.loads(raw_context)
    for result in (policy, context):
        assert result["ok"] is True and result["board"] == native.board, result
        assert result["authority"] == "observation_only"
        assert result["effect_clearance"] == "not_established"
        assert result["policy"] == policy["policy"]
    selected = policy["policy"]
    assert selected["state"] == "valid" and selected["policy_version"] == 2
    assert selected["config"]["transport"] == "local"
    assert selected["config"]["repository"] == "/synthetic/repository"
    assert selected["config"]["integration_target_ref"] == "refs/heads/main"
    assert selected["config"]["local_target_integration"] is False
    assert selected["config"]["review"] == {"required": True, "allowed_profiles": ["reviewer"]}
    assert context["task_id"] == native.task
    view = context["context"]
    assert (view["phase"], view["actor"], view["run_id"]) == ("builder", "builder", run_id)
    assert view["review"]["state"] == "not_recorded" and view["artifact"] is None
    assert logical_state(filename) == committed
    assert native.policy.read_bytes() == policy_bytes
    with capsys.disabled():
        print(f"\nPinned first use: {revision}; {native.board}/{native.task}, "
              "policy valid, builder phase, observation only; records and policy unchanged.")


@pytest.mark.parametrize("stage", ["builder", "reviewer", "returned_builder", "completed"])
def test_native_phase_and_cli_share_handler(native, stage):
    native.claim()
    if stage != "builder":
        native.handoff()
        native.claim(review=True)
    if stage == "returned_builder":
        assert native.kb.request_changes(native.conn, native.task, reason="Synthetic rework", expected_run_id=native.run)[0]
        native.claim()
    if stage == "completed":
        native.complete()
    native.conn.close()
    result = native.query()
    assert result["ok"], result
    view = result["context"]
    assert view["phase"] == stage
    assert view["source"]["repository"] == "/synthetic/repository"
    assert view["actor"] == ("reviewer" if stage in {"reviewer", "completed"} else "builder")
    assert native.public_cli() == result
    assert result["effect_clearance"] == "not_established"
    assert view["review"]["state"] == ("recorded" if stage == "completed" else "not_recorded")
    if stage in {"reviewer", "completed"}:
        assert view["artifact"] == {"kind": "git", "commit": SHA}
    else:
        assert view["artifact"] is None


def test_pending_and_returned_owner(native):
    native.claim()
    native.handoff()
    native.conn.close()
    view = native.query()["context"]
    assert view["phase"] == "awaiting_reviewer"
    assert view["next_owner"] == "reviewer"
    native.conn = connect(board=native.board)
    native.claim(review=True)
    assert native.kb.request_changes(native.conn, native.task, reason="Synthetic rework", expected_run_id=native.run)[0]
    native.conn.close()
    view = native.query()["context"]
    assert view["phase"] == "returned_builder"
    assert view["next_owner"] == "builder"
    assert view["artifact"] is None


def reopen(native):
    assert native.kb.reopen_review_task(native.conn, native.task) is True


def assert_reopened(view, run_id=None):
    """Work belongs to the builder, and nothing from the withdrawn handoff is current."""
    assert view["phase"] == "reopened_builder" and view["next_owner"] == "builder", view
    assert (view["actor"], view["run_id"]) == (("builder", run_id) if run_id else (None, None))
    assert view["artifact"] is None and view["artifact_run_id"] is None
    assert view["review"] == {"state": "not_recorded"}
    assert view["diagnostics"] == ["artifact_not_current"]


def assert_unknown(view, diagnostic):
    assert view["phase"] == "unknown" and view["diagnostics"] == [diagnostic], view
    for field in ("actor", "run_id", "next_owner", "artifact", "artifact_run_id"):
        assert view[field] is None, field
    assert view["review"] == {"state": "unknown"}


def test_reopened_review_names_builder_until_fresh_handoff_and_verdict(native):
    native.claim()
    native.handoff()
    reopen(native)
    history = tuple(native.conn.iterdump())
    result = native.query()
    assert_reopened(result["context"])
    assert native.public_cli() == result
    assert result["effect_clearance"] == "not_established"
    assert tuple(native.conn.iterdump()) == history

    builder_run = native.claim()
    result = native.query()
    assert_reopened(result["context"], builder_run)
    assert native.public_cli() == result

    native.handoff({"commit": OTHER})
    fresh = {"kind": "git", "commit": OTHER}
    view = native.query()["context"]
    assert (view["phase"], view["next_owner"]) == ("awaiting_reviewer", "reviewer")
    assert (view["artifact"], view["artifact_run_id"]) == (fresh, builder_run)
    native.claim(review=True)
    view = native.query()["context"]
    assert (view["phase"], view["artifact"]) == ("reviewer", fresh)
    assert view["review"] == {"state": "not_recorded"}
    native.complete({"approved": True, "review_outcome": "approved", "reviewed_commit": OTHER})
    view = native.query()["context"]
    assert (view["phase"], view["next_owner"], view["artifact"]) == ("completed", None, fresh)
    assert view["review"]["state"] == "recorded" and view["review"]["artifact"] == fresh


def test_verdict_on_withdrawn_artifact_is_not_approval_after_reopen(native):
    native.claim()
    native.handoff()
    reopen(native)
    native.claim()
    native.handoff({"commit": OTHER})
    native.claim(review=True)
    native.complete()  # Approves the first round's SHA.
    view = native.query()["context"]
    assert view["artifact"]["commit"] == OTHER
    assert view["review"] == {"state": "invalid", "diagnostics": ["review_artifact_mismatch"]}


def test_reopen_and_changes_request_remain_distinct_rounds(native):
    native.claim()
    native.handoff()
    reopen(native)
    native.claim()
    native.handoff({"commit": OTHER})
    native.claim(review=True)
    assert native.kb.request_changes(native.conn, native.task, reason="Synthetic rework", expected_run_id=native.run)[0]
    view = native.query()["context"]
    assert (view["phase"], view["next_owner"]) == ("returned_builder", "builder")
    native.claim()
    assert native.query()["context"]["phase"] == "returned_builder"
    native.handoff({"commit": "c" * 40})
    reopen(native)
    assert_reopened(native.query()["context"])


def test_reopen_survives_reclaimed_reviewer_and_builder_runs(native):
    native.claim()
    native.handoff()
    native.claim(review=True)
    assert native.kb.reclaim_task(native.conn, native.task)
    reopen(native)
    assert_reopened(native.query()["context"])
    native.claim()
    assert native.kb.reclaim_task(native.conn, native.task)
    assert_reopened(native.query()["context"])
    retry = native.claim()
    assert_reopened(native.query()["context"], retry)


def test_handoff_without_a_run_does_not_revive_reopened_artifact(native):
    native.claim()
    native.handoff()
    reopen(native)
    # Stock records only a task-scoped event when no run, summary or metadata exists.
    assert native.kb.request_review(native.conn, native.task, reviewer="reviewer")
    assert_unknown(native.query()["context"], "handoff_stale")
    native.claim(review=True)
    view = native.query()["context"]
    assert view["phase"] == "reviewer" and view["artifact"] is None
    assert view["diagnostics"] == ["handoff_stale"]
    native.complete()  # Approves the withdrawn SHA.
    view = native.query()["context"]
    assert view["artifact"] is None
    assert view["review"] == {"state": "invalid", "diagnostics": ["review_handoff_missing"]}


def test_reopen_without_recorded_implementer_names_no_owner(native):
    assert native.kb.assign_task(native.conn, native.task, None)
    native.claim()
    native.handoff()
    reopen(native)
    payload, = native.conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='review_reopened'",
                                   (native.task,)).fetchone()
    assert payload is None
    assert_unknown(native.query()["context"], "handoff_provenance_missing")


def test_reassigned_reopen_names_no_owner(native):
    native.claim()
    native.handoff()
    reopen(native)
    assert native.kb.assign_task(native.conn, native.task, "outsider")
    assert_unknown(native.query()["context"], "reopen_provenance_missing")
    native.claim()
    assert_unknown(native.query()["context"], "reopen_provenance_missing")


def test_adverse_reopen_history_is_unknown(native, service):
    """Damage real native histories in memory; each permutation reuses one store."""
    context, store = service.context, service.store

    def read():
        runs, events = store.history(native.conn, native.task)
        return store.task_row(native.conn, native.task), runs, events

    def one(events, kind):
        return next(e for e in events if e["kind"] == kind)

    def drop(kind):
        return lambda task, runs, events: events.remove(one(events, kind))

    def attribute(kind, value):
        return lambda task, runs, events: one(events, kind)["payload"].update(implementer=value)

    def forget(task, runs, events):
        one(events, "review_reopened")["payload"].clear()

    def append(kind):
        return lambda task, runs, events: events.append(
            {"id": events[-1]["id"] + 1, "run_id": None, "kind": kind, "payload": {"implementer": "builder"}})

    def repeat(task, runs, events):
        reopened = one(events, "review_reopened")
        events.insert(events.index(reopened), {**reopened, "id": reopened["id"] - 0.5})

    def precede(task, runs, events):
        """The only reopen is recorded before the handoff it would have to withdraw."""
        reopened = one(events, "review_reopened")
        events.remove(reopened)
        requested = one(events, "review_requested")
        events.insert(events.index(requested), {**reopened, "id": requested["id"] - 0.5})

    def status(value):
        return lambda task, runs, events: task.update(status=value)

    def later_outcome(value):
        return lambda task, runs, events: runs.append(
            {**runs[0], "id": runs[-1]["id"] + 1, "outcome": value, "metadata": {}})

    provenance = "reopen_provenance_missing"
    shared = [(attribute("review_reopened", "outsider"), provenance), (forget, provenance),
              (attribute("review_reopened", ["builder"]), provenance), (repeat, provenance),
              (attribute("review_requested", "outsider"), "handoff_provenance_missing"),
              (drop("review_requested"), "handoff_provenance_missing")]
    queued = [(drop("review_reopened"), "phase_evidence_incomplete"), (precede, "phase_evidence_incomplete"),
              (append("changes_requested"), "phase_evidence_incomplete"),
              (append("review_requested"), "phase_evidence_incomplete"),
              (append("completed"), "phase_evidence_incomplete"),
              (status("review"), "handoff_stale"), (status("blocked"), "phase_evidence_incomplete"),
              (later_outcome("changes_requested"), "handoff_stale"),
              (later_outcome("completed"), "handoff_stale"),
              (later_outcome("review_requested"), "handoff_provenance_missing")]
    claimed = [(drop("review_reopened"), provenance), (precede, provenance),
               (append("review_reopened"), "active_run_inconsistent"),
               (append("changes_requested"), "active_run_inconsistent")]

    def judge(changes):
        policy = {"state": "valid", "config": git_policy()}
        assert context.project(*read(), policy)["phase"] == "reopened_builder"
        for damage, diagnostic in changes:
            history = read()
            damage(*history)
            assert_unknown(context.project(*history, policy), diagnostic)

    native.claim()
    native.handoff()
    reopen(native)
    task, runs, events = read()
    task["status"] = "todo"  # Stock parks a reopened task here while a parent is unfinished.
    assert_reopened(context.project(task, runs, events, {}))
    judge(shared + queued)
    native.claim()
    judge(shared + claimed)


def test_later_round_event_withholds_recorded_approval(native, service):
    native.claim()
    native.handoff()
    native.claim(review=True)
    native.complete()
    assert native.query()["context"]["review"]["state"] == "recorded"
    runs, events = service.store.history(native.conn, native.task)
    task = service.store.task_row(native.conn, native.task)
    events.append({"id": events[-1]["id"] + 1, "run_id": None, "kind": "review_reopened",
                   "payload": {"implementer": "builder"}})
    policy = {"state": "valid", "config": git_policy()}
    assert_unknown(service.context.project(task, runs, events, policy), "completion_provenance_missing")


@pytest.mark.parametrize("transport", ["local", "ssh"])
def test_policy_source_and_pr_only(native, transport):
    declared = git_policy(transport)
    if transport == "ssh":
        declared["ssh"].update(host="build-host.example.invalid", user="build-user")
    native.write_policy(declared)
    result = native.query("delivery_policy_check")
    config = result["policy"]["config"]
    assert config["transport"] == transport
    if transport == "ssh":
        assert config["ssh"] == declared["ssh"]
        assert native.query()["policy"] == result["policy"]
    assert config["local_target_integration"] is False
    assert config["review"]["allowed_profiles"] == ["reviewer"]
    assert "verify_command" not in config
    assert json.loads(cli("delivery", "policy-check", "--board", native.board).stdout) == result


@pytest.mark.parametrize("config,state", [({"mode": "none"}, "not_applicable"),
                                           ({"mode": "unconfigured"}, "unconfigured"), ([], "invalid")])
def test_policy_states(native, config, state):
    native.write_policy(config)
    assert native.query("delivery_policy_check")["policy"]["state"] == state


@pytest.mark.parametrize("change,diagnostic", [
    ({"integration_target_ref": "main"}, "integration_target_ref_invalid"),
    ({"integration_target_ref": "refs/heads/../main"}, "integration_target_ref_invalid"),
    ({"review": {"required": True, "allowed_profiles": []}}, "review_policy_invalid"),
    ({"review": {"required": False, "allowed_profiles": ["reviewer"]}}, "review_policy_invalid"),
    ({"review": {"required": True, "allowed_profiles": ["reviewer", "reviewer"]}}, "review_policy_invalid"),
    ({"local_target_integration": "false"}, "local_target_integration_invalid"),
    ({"local_target_integration": None}, "local_target_integration_invalid"),
    ({"repository": "relative"}, "source_policy_invalid"),
    pytest.param({"transport": "ssh", "ssh": {"host": "example.invalid", "user": "synthetic", "port": 0}},
                 "ssh_invalid", id="ssh-port"),
    pytest.param({"transport": "ssh", "ssh": {"host": "-example.invalid", "user": "synthetic", "port": 2222}},
                 "ssh_invalid", id="ssh-leading-dash-host"),
    pytest.param({"transport": "ssh", "ssh": {"host": "example.invalid", "user": "-synthetic", "port": 2222}},
                 "ssh_invalid", id="ssh-leading-dash-user"),
])
def test_policy_invariants(change, diagnostic):
    # Field-level permutations need no task, SQLite store, or plugin discovery.
    from delivery.policy import board_config, QueryError
    with pytest.raises(QueryError, match=f"^{diagnostic}$"):
        board_config({**git_policy(), **change})


def test_invalid_integration_reaches_both_tools(native):
    native.write_policy({**git_policy(), "local_target_integration": None})
    for name in ("delivery_policy_check", "delivery_context"):
        result = native.query(name)
        assert result["ok"] is True
        assert result["policy"] == {"state": "invalid", "diagnostics": ["local_target_integration_invalid"]}


def test_missing_malformed_and_unselected_policy(native):
    native.policy.unlink()
    assert native.query("delivery_policy_check")["policy"]["state"] == "missing"
    native.policy.write_text("[]")
    assert native.query("delivery_policy_check")["policy"]["state"] == "invalid"
    native.policy.write_text("{")
    assert native.query("delivery_policy_check")["policy"]["state"] == "invalid"
    native.policy.write_text(json.dumps({"policy_version": 2, "boards": {"foreign": "PRIVATE_FOREIGN_CANARY"}}))
    assert native.query("delivery_policy_check")["policy"]["state"] == "unconfigured"


@pytest.fixture
def validation_file(installed, tmp_path, monkeypatch):
    home = tmp_path / "operator"
    shutil.copytree(installed, home)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    folder = home / "kanban"
    folder.mkdir(exist_ok=True)
    return folder / "delivery-policy.json"


@pytest.fixture
def operator(validation_file):
    """Discover the installed command once per isolated operator home."""
    from hermes_cli.plugins import PluginManager
    manager = PluginManager()
    try:
        manager.discover_and_load()
        yield manager
    finally:
        manager.unload()


def mixed_policy():
    return {"policy_version": 2,
            "boards": {"project": git_policy(), "remote-build": git_policy("ssh"),
                       "inbox": {"mode": "none"}, "future-board": {"mode": "unconfigured"}},
            "defaults": {"deployment": "PRIVATE_FREE_FORM_CANARY",
                         "review": {"required": True, "allowed_profiles": ["default-reviewer"]}},
            "local_source_roots": ["/PRIVATE_EXTENSION_CANARY"]}


def whole_policy_reply(status, *global_flags, manager=None):
    out, err = delivery_output("policy-validate", status=status, manager=manager, global_flags=global_flags)
    assert len(out.encode("utf-8")) <= 32768
    output = out + err
    assert not any(value in output for value in ("PRIVATE_", "/synthetic/", "refs/heads/",
                                                  "example.invalid", "default-reviewer",
                                                  "delivery-policy.json", "Traceback"))
    reply = json.loads(out)
    assert reply["ok"] is (status == 0)
    assert reply["authority"] == "observation_only" and reply["effect_clearance"] == "not_established"
    return reply


def test_policy_validate_complete_mixed_policy_without_board_store(validation_file):
    raw = json.dumps(mixed_policy()).encode()
    validation_file.write_bytes(raw)
    assert set(validation_file.parent.iterdir()) == {validation_file}
    assert whole_policy_reply(0) == {"ok": True, "schema_version": 1, "state": "valid",
                                     "authority": "observation_only", "effect_clearance": "not_established",
                                     "boards_checked": 4, "diagnostics": [], "omitted_diagnostics": 0}
    assert set(validation_file.parent.iterdir()) == {validation_file}
    assert validation_file.read_bytes() == raw
    assert not (validation_file.parent.parent / "kanban.db").exists()


def test_policy_validate_rejects_bad_siblings_without_breaking_selected_queries(native):
    run = native.claim()
    native.conn.close()
    doc = mixed_policy()
    doc["boards"]["remote-build"]["ssh"]["port"] = "2222"
    doc["boards"]["missing-review"] = git_policy()
    del doc["boards"]["missing-review"]["review"]
    doc["boards"]["\nPRIVATE_BAD_BOARD_CANARY"] = {"mode": "none"}
    doc["boards"]["bad-ref"] = dict(git_policy(), integration_target_ref="PRIVATE_REF_CANARY")
    raw = json.dumps(doc).encode()
    native.policy.write_bytes(raw)
    reply = whole_policy_reply(1, manager=native.manager)
    assert reply["state"] == "invalid" and reply["boards_checked"] == 7
    assert reply["diagnostics"] == [
        {"location": "boards[2]", "board": "remote-build", "code": "ssh_invalid"},
        {"location": "boards[5]", "board": "missing-review", "code": "review_policy_invalid"},
        {"location": "boards[6]", "code": "board_key_invalid"},
        {"location": "boards[7]", "board": "bad-ref", "code": "integration_target_ref_invalid"},
    ]
    assert reply["omitted_diagnostics"] == 0
    selected, _, context, _ = public_policy_replies(native)
    assert selected["policy"] == context["policy"] and selected["policy"]["state"] == "valid"
    assert context["task_id"] == native.task and context["context"]["run_id"] == run
    assert context["context"]["phase"] == "builder" and native.policy.read_bytes() == raw


def members(value: dict) -> str:
    return json.dumps(value)[1:-1]


FOREIGN_ENTRY = '"foreign":{"PRIVATE_FOREIGN_CANARY":"PRIVATE_FOREIGN_CANARY"}'
UNREVIEWED = members({key: value for key, value in git_policy().items() if key != "review"})
DUPLICATE_POLICY = {"state": "invalid", "diagnostics": ["policy_duplicate_key"]}


def spliced_policy(project: str, *, boards: str = FOREIGN_ENTRY, envelope: str = "") -> bytes:
    """Raw text, so repeated (and escaped) keys reach the decoder as written."""
    prefix = envelope + "," if envelope else ""
    return ('{%s"policy_version":2,"boards":{"project":{%s},%s}}' % (prefix, project, boards)).encode()


def public_policy_replies(native) -> list[dict]:
    """The same selected policy through both registered tools and both CLI commands."""
    out, err = delivery_output("policy-check", "--board", native.board, status=0, manager=native.manager)
    assert "PRIVATE_" not in out + err
    replies = [native.query("delivery_policy_check"), json.loads(out)]
    contexts = [native.query(), native.public_cli()]
    assert replies[0] == replies[1] and contexts[0] == contexts[1]
    assert contexts[0]["policy"] == replies[0]["policy"]
    return [*replies, *contexts]


AMBIGUOUS_SELECTIONS = [
    pytest.param(spliced_policy(members(git_policy()) + ',"local_target_integration":true'),
                 id="conflicting-integration"),
    pytest.param(spliced_policy(members(git_policy()) + r',"local_target_\u0069ntegration":true'),
                 id="escaped-integration"),
    pytest.param(spliced_policy(members(git_policy()), boards=r'"\u0070roject":{"mode":"none"},' + FOREIGN_ENTRY),
                 id="escaped-board"),
    pytest.param(spliced_policy(UNREVIEWED + ',"review":{"required":true,"allowed_profiles":["reviewer"],'
                                r'"allowed_\u0070rofiles":["outsider"]}'), id="nested-review"),
    pytest.param(spliced_policy(members(git_policy()),
                                envelope=r'"defaults":{"push":"forbidden","p\u0075sh":"allowed"}'), id="defaults"),
    pytest.param(spliced_policy(members(git_policy()), envelope='"policy_version":1'), id="version"),
    pytest.param(spliced_policy(members(git_policy()), envelope='"boards":{}'), id="boards"),
]


@pytest.mark.parametrize("raw", AMBIGUOUS_SELECTIONS)
def test_selected_queries_refuse_ambiguity_affecting_the_board(native, raw):
    run = native.claim()
    native.conn.close()
    native.policy.write_bytes(raw)
    replies = public_policy_replies(native)
    for reply in replies:
        assert reply["ok"] is True and reply["board"] == native.board
        assert reply["policy"] == DUPLICATE_POLICY
        assert reply["authority"] == "observation_only" and reply["effect_clearance"] == "not_established"
    # Accessible native task facts survive the policy refusal.
    assert replies[2]["context"]["phase"] == "builder" and replies[2]["context"]["run_id"] == run
    # The whole-document check reports the same ambiguity.
    reply = whole_policy_reply(1, manager=native.manager)
    assert reply["boards_checked"] is None
    assert reply["diagnostics"] == [{"location": "document", "code": "policy_duplicate_key"}]
    assert native.policy.read_bytes() == raw


@pytest.mark.parametrize("raw", [
    pytest.param(spliced_policy(members(git_policy()),
                                boards='"foreign":{"PRIVATE_FOREIGN_CANARY":"a","PRIVATE_FOREIGN_CANARY":"b"}'),
                 id="foreign-entry"),
    pytest.param(spliced_policy(members(git_policy()), boards=FOREIGN_ENTRY + r',"\u0066oreign":{"mode":"none"}'),
                 id="foreign-key"),
    pytest.param(spliced_policy(members(git_policy()), envelope='"local_source_roots":["/PRIVATE_EXTENSION_CANARY"],'
                                                            '"local_source_roots":[]'), id="extension"),
])
def test_ambiguity_confined_elsewhere_does_not_control_selection(native, raw):
    native.claim()
    native.conn.close()
    clean = public_policy_replies(native)[0]["policy"]
    assert clean["state"] == "valid"
    native.policy.write_bytes(raw)
    assert all(reply["policy"] == clean for reply in public_policy_replies(native))
    # Whole-document validation stays strict about the same bytes.
    assert whole_policy_reply(1, manager=native.manager)["diagnostics"] == [{"location": "document", "code": "policy_duplicate_key"}]


@pytest.mark.parametrize("declared", ["omitted", False, True])
def test_local_target_integration_omitted_is_unknown_not_true(native, declared):
    config = git_policy()
    if declared == "omitted":
        del config["local_target_integration"]
    else:
        config["local_target_integration"] = declared
    native.write_policy(config)
    native.claim()
    native.conn.close()
    for reply in public_policy_replies(native):
        selected = reply["policy"]["config"]
        assert selected["local_target_integration"] is (None if declared == "omitted" else declared)
        # Target integration and categorical push restriction are separate facts.
        assert selected["effects"]["push"] == "operator-required"
        assert reply["effect_clearance"] == "not_established"


def test_restricted_instance_sees_only_permitted_ambiguity(native):
    import hermes_yaml as yaml
    config_path = native.home / "config.yaml"
    config = yaml.safe_load(config_path.read_text())
    entry = config["plugins"].setdefault("entries", {}).setdefault("kanban-delivery", {})
    entry["settings"] = {"allowed_boards": [native.board]}
    config_path.write_text(yaml.safe_dump(config))
    native.claim()
    native.conn.close()
    native.policy.write_bytes(spliced_policy(members(git_policy()) + ',"local_target_integration":true',
                                             boards='"foreign":{"mode":"none","mode":"git"}'))
    assert all(reply["policy"] == DUPLICATE_POLICY for reply in public_policy_replies(native))
    fenced = {"ok": False, "error": "profile_board_fence"}
    assert native.query("delivery_policy_check", board="foreign") == fenced
    outside, err = delivery_output("policy-check", "--board", "foreign", status=1, manager=native.manager)
    assert json.loads(outside) == fenced and "PRIVATE_" not in err
    # A restricted instance still cannot run the whole-document check.
    assert whole_policy_reply(1, manager=native.manager)["diagnostics"] == [{"location": "access", "code": "profile_board_fence"}]


@pytest.mark.parametrize("raw,code,location", [
    (None, "policy_missing", "document"),
    (b'{"PRIVATE_BAD_JSON_CANARY":', "policy_malformed", "document"),
    (b'[]', "policy_version_invalid", "document"),
    (b'{"boards":{}}', "policy_version_invalid", "document"),
    (b'{"policy_version":2.0,"boards":{}}', "policy_version_invalid", "document"),
    (b'{"policy_version":2}', "policy_boards_invalid", "boards"),
    (b'{"policy_version":2,"boards":[]}', "policy_boards_invalid", "boards"),
    (b'{"policy_version":2,"boards":{},"extra":NaN}', "policy_malformed", "document"),
])
def test_policy_validate_document_failure(operator, validation_file, raw, code, location):
    if raw is not None:
        validation_file.write_bytes(raw)
    reply = whole_policy_reply(1, manager=operator)
    assert reply["state"] == ("missing" if raw is None else "invalid")
    assert reply["diagnostics"] == [{"location": location, "code": code}]
    assert reply["boards_checked"] is None and reply["omitted_diagnostics"] == 0
    assert (validation_file.read_bytes() if validation_file.exists() else None) == raw


@pytest.mark.parametrize("kind,code", [("fifo", "policy_not_regular"), ("directory", "policy_not_regular"),
                                       ("unreadable", "policy_unreadable"), ("link", "policy_path_fence"),
                                       ("nesting", "policy_nesting_limit")])
def test_policy_validate_file_fences_and_failures(operator, validation_file, kind, code):
    if kind == "fifo":
        os.mkfifo(validation_file)
    elif kind == "directory":
        validation_file.mkdir()
    elif kind == "unreadable":
        validation_file.write_text(json.dumps(mixed_policy()))
        validation_file.chmod(0)
    elif kind == "link":
        target = validation_file.with_name("PRIVATE_POLICY_LINK_CANARY")
        target.write_text(json.dumps(mixed_policy()))
        validation_file.symlink_to(target)
    else:
        # As with the selected path, exercise the accelerated JSON decoder's real limit.
        validation_file.write_bytes(b"[" * 250_000 + b"]" * 250_000)
    mode = validation_file.lstat().st_mode
    try:
        reply = whole_policy_reply(1, manager=operator)
        assert reply["state"] == ("refused" if kind == "link" else "invalid")
        assert reply["diagnostics"] == [{"location": "document", "code": code}]
        assert reply["boards_checked"] is None
        assert validation_file.lstat().st_mode == mode
    finally:
        if kind == "unreadable":
            validation_file.chmod(0o600)


@pytest.mark.parametrize("size", [1048576, 1048577])
def test_policy_validate_file_byte_limit(operator, validation_file, size):
    raw = json.dumps(dict(mixed_policy(), padding="é"), ensure_ascii=False).encode()
    raw += b" " * (size - len(raw))
    validation_file.write_bytes(raw)
    reply = whole_policy_reply(0 if size == 1048576 else 1, manager=operator)
    assert reply["diagnostics"] == ([] if size == 1048576 else
                                    [{"location": "document", "code": "policy_size_limit"}])


def test_policy_validate_caps_diagnostics_without_hiding_failure_totals(operator, validation_file):
    keys = [f"{i:03}" + "a" * 125 for i in range(129)]
    boards = dict.fromkeys(keys, {"mode": "git", "repository": "/PRIVATE_REPO_CANARY"})
    boards["valid-after-cap"] = {"mode": "none"}
    validation_file.write_text(json.dumps({"policy_version": 2, "boards": boards}))
    reply = whole_policy_reply(1, manager=operator)
    assert reply["boards_checked"] == 130 and reply["omitted_diagnostics"] == 1
    assert reply["diagnostics"] == [{"location": f"boards[{i}]", "board": key,
                                     "code": "source_policy_invalid"}
                                    for i, key in enumerate(keys[:128], 1)]


def registered_policy_validation(manager, policy_file, capsys):
    """Audit only the real registered adapter, not native CLI startup bookkeeping."""
    command = manager._cli_commands["delivery"]
    parser = argparse.ArgumentParser()
    command["setup_fn"](parser)
    args = parser.parse_args(["policy-validate"])
    observed, attempted = [], []
    reads = VALIDATION_READS.set((str(policy_file), observed))
    effects = AUDIT.set(attempted)
    status = 0
    try:
        command["handler_fn"](args)
    except SystemExit as exc:
        status = exc.code
    finally:
        AUDIT.reset(effects)
        VALIDATION_READS.reset(reads)
    assert attempted == []
    out, err = capsys.readouterr()
    assert "PRIVATE_" not in out + err
    return status, json.loads(out), observed


def test_policy_validate_reads_once_without_store_or_effects(native, capsys):
    native.policy.write_text(json.dumps(mixed_policy()))
    status, reply, observed = registered_policy_validation(native.manager, native.policy, capsys)
    assert status == 0 and reply["state"] == "valid" and observed == ["open"]


@pytest.mark.parametrize("operation", ["policy-validate", "policy-sync"])
@pytest.mark.parametrize("scope", ["profile", "legacy", "managed", "unrestricted"])
def test_whole_policy_uses_category_plugin_identity(validation_file, tmp_path, monkeypatch, capsys, scope, operation):
    import hermes_yaml as yaml
    from hermes_cli import kanban_db as kb
    from hermes_cli.plugins import PluginManager

    home = validation_file.parent.parent
    plugins = home / "plugins"
    plugin_id = "integrations/delivery-operator"
    category_plugin = plugins / plugin_id
    category_plugin.parent.mkdir()
    (plugins / "kanban-delivery").rename(category_plugin)
    validation_file.write_text(json.dumps(mixed_policy()))
    if operation == "policy-sync":
        kb.create_board("project")

    manager = PluginManager()
    try:
        manager.discover_and_load()
        command = manager._cli_commands["delivery"]
        assert (command["plugin"], command["plugin_key"]) == ("kanban-delivery", plugin_id)

        # Change the profile or overlay after discovery so the first handler
        # cannot inherit a warmed native settings lookup for this configuration.
        config_path = home / "config.yaml"
        config = yaml.safe_load(config_path.read_text())
        if scope == "managed":
            managed = tmp_path / "managed"
            managed.mkdir()
            monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
            config_path, config = managed / "config.yaml", {"plugins": {}}
        entries = config["plugins"].setdefault("entries", {})
        key = "kanban-delivery" if scope == "unrestricted" else plugin_id
        subtree = "config" if scope == "legacy" else "settings"
        entries[key] = {subtree: {"allowed_boards": ["project"]}}
        config_path.write_text(yaml.safe_dump(config))

        if operation == "policy-sync":
            expected = 0 if scope == "unrestricted" else 1
            flags = [] if expected == 0 else ["--apply"]
            status, reply, observed = registered_policy_sync(manager, validation_file, capsys, *flags, read_only=True)
            assert status == expected and sync_reply(expected, *flags) == reply
            if expected == 0:
                assert reply["state"] == "preview" and observed == SYNC_PROJECT_READS
            else:
                assert reply["state"] == "refused" and reply["error"] == "profile_board_fence"
                assert observed == []
            return
        status, reply, observed = registered_policy_validation(manager, validation_file, capsys)
    finally:
        manager.unload()

    if scope == "unrestricted":
        assert status == 0 and observed == ["open"]
        assert reply["state"] == "valid" and reply["boards_checked"] == 4
    else:
        assert status == 1 and observed == []
        assert reply["state"] == "refused" and reply["boards_checked"] is None
        assert reply["diagnostics"] == [{"location": "access", "code": "profile_board_fence"}]
        selected = cli("delivery", "policy-check", "--board", "remote-build", check=False)
        assert selected.returncode == 1
        assert json.loads(selected.stdout) == {"ok": False, "error": "profile_board_fence"}
    assert whole_policy_reply(status) == reply


@pytest.mark.parametrize("scope,code", [
    ("allowlist", "profile_board_fence"), ("empty", "profile_board_fence"),
    ("malformed", "profile_board_fence"), ("null", "profile_board_fence"),
    ("legacy", "profile_board_fence"), ("managed", "profile_board_fence"),
    ("worker", "worker_policy_fence"), ("incomplete", "worker_policy_fence"),
    ("claim-only", "worker_policy_fence"), ("delegated", "worker_policy_fence"),
    ("foreign-root", "store_fence"),
])
def test_policy_validate_refuses_before_policy_read(native, monkeypatch, tmp_path, capsys, scope, code):
    import hermes_yaml as yaml

    native.policy.write_text(json.dumps(mixed_policy()))
    allowlists = {"allowlist": [native.board], "empty": [], "malformed": "PRIVATE_ALLOWLIST_CANARY", "null": None,
                  "legacy": [native.board], "managed": [native.board]}
    if scope in allowlists:
        if scope == "managed":
            managed = tmp_path / "managed"
            managed.mkdir()
            monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
            config_path = managed / "config.yaml"
            config = {"plugins": {}}
        else:
            config_path = native.home / "config.yaml"
            config = yaml.safe_load(config_path.read_text())
        entry = config["plugins"].setdefault("entries", {}).setdefault("kanban-delivery", {})
        entry["config" if scope == "legacy" else "settings"] = {"allowed_boards": allowlists[scope]}
        config_path.write_text(yaml.safe_dump(config))
    elif scope == "worker":
        native.claim()
        pin(native, monkeypatch, "builder")
    elif scope == "incomplete":
        monkeypatch.setenv("HERMES_KANBAN_TASK", "")
    elif scope == "claim-only":
        monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", "PRIVATE_CLAIM_CANARY")
    elif scope == "delegated":
        monkeypatch.setenv("HERMES_DELEGATED_CHILD_CONTEXT", "1")
    else:
        monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "PRIVATE_ROOT_CANARY"))
    reply = whole_policy_reply(1, manager=native.manager)
    assert reply["state"] == "refused" and reply["boards_checked"] is None
    assert reply["diagnostics"] == [{"location": "access", "code": code}]
    status, audited, observed = registered_policy_validation(native.manager, native.policy, capsys)
    assert status == 1 and audited == reply and observed == []


def test_policy_validate_fails_closed_on_malformed_profile_config(native, capsys):
    # A native loader falling back to defaults here would lose any allowlist.
    native.policy.write_text(json.dumps(mixed_policy()))
    (native.home / "config.yaml").write_text("plugins: [PRIVATE_BROKEN_CONFIG_CANARY\n")
    status, reply, observed = registered_policy_validation(native.manager, native.policy, capsys)
    assert status == 1 and reply["state"] == "unavailable" and observed == []
    assert reply["diagnostics"] == [{"location": "access", "code": "policy_validation_unavailable"}]


def test_policy_validate_does_not_enter_non_file_config_backend(native, capsys, monkeypatch):
    monkeypatch.setenv("HERMES_CONFIG_BACKEND", "remote")
    status, reply, observed = registered_policy_validation(native.manager, native.policy, capsys)
    assert status == 1 and reply["state"] == "refused" and observed == []
    assert reply["diagnostics"] == [{"location": "access", "code": "profile_config_fence"}]


def test_policy_validate_rechecks_the_bound_profile(native, tmp_path, capsys):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(tmp_path / "another-profile")
    try:
        status, reply, observed = registered_policy_validation(native.manager, native.policy, capsys)
    finally:
        reset_hermes_home_override(token)
    assert status == 1 and reply["state"] == "refused" and observed == []
    assert reply["diagnostics"] == [{"location": "access", "code": "profile_fence"}]


def test_policy_validate_has_no_runtime_selector(validation_file):
    validation_file.write_text(json.dumps(mixed_policy()))
    for flag, value in [("--board", "default"), ("--policy", "/another-policy")]:
        completed = cli("delivery", "policy-validate", flag, value, check=False)
        assert completed.returncode == 2 and not completed.stdout
        assert "unrecognized arguments" in completed.stderr
    reply = whole_policy_reply(1, "--profile", "default")
    assert reply["state"] == "refused" and reply["boards_checked"] is None
    assert reply["diagnostics"] == [{"location": "access", "code": "profile_fence"}]


def sync_reply(status=0, *flags, global_flags=(), manager=None):
    out, err = delivery_output("policy-sync", *flags, status=status, manager=manager, global_flags=global_flags)
    assert len(out.encode("utf-8")) <= 32768
    output = out + err
    assert not any(value in output for value in ("PRIVATE_", "delivery-policy.json", "Traceback",
                                                  "/synthetic/", "refs/heads/", "reviewer"))
    reply = json.loads(out)
    assert reply["ok"] is (status == 0)
    return reply


SYNC_PROJECT_READS = [("open", "."), ("open", "delivery-policy.json"), ("open", "boards"),
                      ("os.scandir", "boards"), ("open", "boards/project"), ("open", "boards/project/board.json")]


def registered_policy_sync(manager, policy_file, capsys, *flags, read_only=False):
    command = manager._cli_commands["delivery"]
    parser = argparse.ArgumentParser()
    command["setup_fn"](parser)
    args = parser.parse_args(["policy-sync", *flags])
    observed, attempted = [], []
    real_open = os.open

    def open_with_parent(path, flags, mode=0o777, *, dir_fd=None):
        # CPython's pre-open event carries the path but not dir_fd. Supply the
        # parent for attribution without dropping failed opens or replacing I/O.
        token = SYNC_OPEN_PARENT.set(dir_fd)
        try:
            return real_open(path, flags, mode, dir_fd=dir_fd)
        finally:
            SYNC_OPEN_PARENT.reset(token)

    status = 0
    with patch.object(os, "open", open_with_parent):
        access = SYNC_ACCESS.set((policy_file, observed))
        effects = AUDIT.set(attempted) if read_only else None
        try:
            command["handler_fn"](args)
        except SystemExit as exc:
            status = exc.code
        finally:
            if effects is not None:
                AUDIT.reset(effects)
            SYNC_ACCESS.reset(access)
    assert attempted == [] and "sqlite3.connect" not in observed
    out, err = capsys.readouterr()
    assert "PRIVATE_" not in out + err
    return status, json.loads(out), observed


def test_policy_sync_installed_preview_apply_and_repeat(validation_file):
    from hermes_cli import kanban_db as kb

    kb.create_board("project", default_workdir="/PRIVATE_ALREADY_REGISTERED")
    kb.create_board("triage", name="PRIVATE_BOARD_DISPLAY")
    kb.create_board("build", default_workdir="/PRIVATE_DO_NOT_PROBE")
    kb.create_board("retired")
    kb.remove_board("retired", archive=True)
    kb.write_board_metadata("default", default_workdir="/PRIVATE_INBOX_WORKSPACE")
    stub = kb.boards_root() / "db-only"
    stub.mkdir()
    (stub / "kanban.db").write_bytes(b"not a usable sqlite database")
    pointer = validation_file.parent / "current"
    pointer.write_text("project\n")

    # A float round trip would lose precision. An escaped boards key tests
    # that insertion follows JSON structure rather than a spelling match.
    doc = mixed_policy()
    doc["boards"]["project"].update(enforcement={"history": ["PRIVATE_ENFORCEMENT"]})
    raw = json.dumps(doc, indent=2).replace('"boards"', r'"\u0062oards"', 1).encode()
    raw = raw[:-1] + b', "exact": 0.12345678901234567890123456789}\n'
    validation_file.write_bytes(raw)
    validation_file.chmod(0o640)
    before = validation_file.stat()
    unrelated = {p: p.read_bytes() for p in validation_file.parent.rglob("*")
                 if p.is_file() and p != validation_file}
    preview = sync_reply()
    proposals = [{"board": "build", "mode": "unconfigured"}, {"board": "default", "mode": "none"},
                 {"board": "triage", "mode": "none"}]
    assert preview == {"ok": True, "schema_version": 1, "state": "preview", "boards_scanned": 5,
                       "registered": 1, "archived": 1, "missing": 3, "omitted": 0, "proposals": proposals}
    assert validation_file.read_bytes() == raw and validation_file.stat().st_ino == before.st_ino
    assert sync_reply(0, "--apply") == dict(preview, state="applied")
    persisted = validation_file.read_bytes()
    actual = json.loads(persisted)
    assert actual.pop("exact") == json.loads(raw)["exact"]
    assert b'"exact": 0.12345678901234567890123456789' in persisted
    boards = actual["boards"]
    for slug, mode in [("build", "unconfigured"), ("triage", "none")]:
        entry = boards.pop(slug)
        assert entry["mode"] == mode and set(entry) <= {"mode", "reason"}
    inbox = boards.pop("default")
    assert inbox["mode"] == "none" and inbox["advisory"].startswith("non-moving:")
    assert inbox["role"] == "general-inbox-triage-lightweight-coordination"
    assert actual == doc
    after = validation_file.stat()
    assert (after.st_uid, after.st_gid, stat.S_IMODE(after.st_mode)) == (before.st_uid, before.st_gid, 0o640)
    assert whole_policy_reply(0)["boards_checked"] == 7
    assert sync_reply(0, "--apply") == dict(preview, state="unchanged", registered=4, missing=0, proposals=[])
    assert validation_file.read_bytes() == persisted and validation_file.stat().st_ino == after.st_ino
    assert {p: p.read_bytes() for p in validation_file.parent.rglob("*")
            if p.is_file() and p != validation_file} == unrelated
    assert not (validation_file.parent.parent / "kanban.db").exists()


def test_policy_sync_attempts_no_effects_for_preview_or_unchanged(native, capsys):
    native.policy.write_text(json.dumps(mixed_policy()))
    status, reply, access = registered_policy_sync(native.manager, native.policy, capsys, read_only=True)
    assert status == 0 and reply["state"] == "preview"
    assert access == SYNC_PROJECT_READS
    assert reply["proposals"] == [{"board": "default", "mode": "none"}]
    assert sync_reply(0, "--apply", manager=native.manager)["state"] == "applied"
    status, reply, access = registered_policy_sync(native.manager, native.policy, capsys, "--apply", read_only=True)
    assert status == 0 and reply["state"] == "unchanged" and access == SYNC_PROJECT_READS
    assert native.query("delivery_policy_check")["policy"]["state"] == "valid"


@pytest.mark.parametrize("signal_name,code", [("HERMES_SESSION_SOURCE", "worker_policy_fence"),
                                             ("HERMES_KANBAN_HOME", "store_fence")])
def test_policy_sync_refuses_before_access(native, monkeypatch, tmp_path, capsys, signal_name, code):
    value = "kanban" if signal_name == "HERMES_SESSION_SOURCE" else str(tmp_path / "PRIVATE_ROOT")
    monkeypatch.setenv(signal_name, value)
    reply = sync_reply(1, "--apply", manager=native.manager)
    assert reply["state"] == "refused" and reply["error"] == code
    assert registered_policy_sync(native.manager, native.policy, capsys, "--apply", read_only=True) == (1, reply, [])


def test_policy_sync_requires_the_exact_switch_and_refuses_explicit_profile(validation_file):
    validation_file.write_text(json.dumps(mixed_policy()))
    for args in [("--app",), ("--apply=1",), ("--policy", "ignored"), ("--board", "default")]:
        completed = cli("delivery", "policy-sync", *args, check=False)
        assert completed.returncode == 2 and not completed.stdout
    assert sync_reply(1, "--apply", global_flags=("--profile", "default"))["error"] == "profile_fence"
    assert sync_reply()["proposals"] == [{"board": "default", "mode": "none"}]


def test_policy_sync_distinguishes_active_profile_from_explicit_selection(validation_file, installed):
    home = validation_file.parent.parent
    shutil.copytree(installed, home / "profiles" / "operator")
    (home / "active_profile").write_text("operator\n")
    validation_file.write_text(json.dumps(mixed_policy()))
    assert sync_reply()["proposals"] == [{"board": "default", "mode": "none"}]
    assert sync_reply(1, "--apply", global_flags=("--profile", "operator"))["error"] == "profile_fence"


@pytest.mark.parametrize("raw,code", [(None, "policy_missing"),
                                     (b'{"policy_version":2,"boards":{"broken":{}}}', "policy_invalid"),
                                     (b'{"policy_version":2,"boards":{},"boards":{}}', "policy_duplicate_key")])
def test_policy_sync_will_not_initialize_or_repair_policy(operator, validation_file, raw, code):
    if raw is not None:
        validation_file.write_bytes(raw)
    assert sync_reply(1, "--apply", manager=operator)["error"] == code
    assert (validation_file.read_bytes() if validation_file.exists() else None) == raw
    assert set(validation_file.parent.iterdir()) == ({validation_file} if raw is not None else set())


@pytest.mark.parametrize("damage,code", [("incomplete", "inventory_invalid"), ("duplicate", "inventory_invalid"),
                                         ("unreadable", "inventory_invalid"), ("link", "inventory_invalid"),
                                         ("alias", "inventory_invalid"), ("fifo", "inventory_invalid"),
                                         ("large", "inventory_metadata_limit"), ("root-link", "inventory_invalid")])
def test_policy_sync_refuses_unreliable_inventory(operator, validation_file, tmp_path, damage, code):
    from hermes_cli import kanban_db as kb

    raw = json.dumps(mixed_policy()).encode()
    validation_file.write_bytes(raw)
    kb.create_board("otherwise-eligible")
    kb.create_board("location")
    marker = kb.board_metadata_path("location")
    if damage == "incomplete":
        marker.write_text('{"slug":"location","archived":false}')
    elif damage == "duplicate":
        marker.write_text('{"slug":"location","archived":false,"archived":true,"default_workdir":null}')
    elif damage == "unreadable":
        marker.chmod(0)
    elif damage == "link":
        target = tmp_path / "PRIVATE_TARGET"
        marker.rename(target)
        marker.symlink_to(target)
    elif damage == "alias":
        marker.parent.rename(marker.parent.with_name("Location"))
    elif damage == "fifo":
        marker.unlink()
        os.mkfifo(marker)
    elif damage == "large":
        marker.write_bytes(b" " * 65537)
    else:
        target = tmp_path / "PRIVATE_INVENTORY"
        kb.boards_root().rename(target)
        kb.boards_root().symlink_to(target, target_is_directory=True)
    result = sync_reply(1, "--apply", manager=operator)
    assert result["error"] == code and "proposals" not in result
    assert validation_file.read_bytes() == raw
    assert set(validation_file.parent.iterdir()) == {validation_file, kb.boards_root()}


@pytest.mark.parametrize("damage,code", [("link", "policy_path_fence"), ("hardlink", "policy_path_fence"),
                                         ("special-mode", "policy_protection_unsupported")])
def test_policy_sync_will_not_remove_existing_file_protections(operator, validation_file, tmp_path, damage, code):
    raw = json.dumps(mixed_policy()).encode()
    validation_file.write_bytes(raw)
    target = tmp_path / "PRIVATE_ORIGINAL"
    if damage == "link":
        validation_file.rename(target)
        validation_file.symlink_to(target)
    elif damage == "hardlink":
        os.link(validation_file, target)
        assert validation_file.lstat().st_nlink == 2
    else:
        validation_file.chmod(0o4640)
        assert stat.S_IMODE(validation_file.lstat().st_mode) == 0o4640
    before = validation_file.lstat()
    entries = set(validation_file.parent.iterdir())
    assert sync_reply(1, "--apply", manager=operator)["error"] == code
    assert_policy_file_preserved(validation_file, raw, before)
    assert set(validation_file.parent.iterdir()) == entries
    if damage != "special-mode":
        assert target.read_bytes() == raw


def assert_policy_file_preserved(filename, raw, before):
    after = filename.lstat()
    assert os.path.samestat(after, before) and filename.read_bytes() == raw
    assert (after.st_mode, after.st_uid, after.st_gid, after.st_nlink) == (
        before.st_mode, before.st_uid, before.st_gid, before.st_nlink)


def test_policy_sync_will_not_remove_policy_xattrs(native, monkeypatch, capsys):
    filename = native.policy
    raw = json.dumps(mixed_policy()).encode()
    filename.write_bytes(raw)
    filename.chmod(0o640)
    attribute, value = "user.delivery-test", b"protection"
    unsupported = None
    try:
        os.setxattr(filename, attribute, value)
    except OSError as exc:
        if exc.errno not in {errno.ENOTSUP, errno.EOPNOTSUPP}:
            raise
        unsupported = exc.errno

    before = filename.lstat()
    entries = set(filename.parent.iterdir())
    assert stat.S_IMODE(before.st_mode) == 0o640 and before.st_uid == os.geteuid() and before.st_nlink == 1
    if unsupported is None:
        assert os.getxattr(filename, attribute) == value
        assert sync_reply(1, "--apply", manager=native.manager)["error"] == "policy_protection_unsupported"
        assert os.getxattr(filename, attribute) == value
    else:
        assert_policy_xattr_signal(native, monkeypatch, capsys, before, attribute)
        warnings.warn(f"Real policy xattr persistence not exercised (fixture setxattr errno {unsupported}); "
                      "verified the descriptor-bound refusal instead.", RuntimeWarning)
    assert_policy_file_preserved(filename, raw, before)
    assert set(filename.parent.iterdir()) == entries


def assert_policy_xattr_signal(native, monkeypatch, capsys, policy_info, attribute):
    real_listxattr = os.listxattr
    witnessed = []

    def listxattr(path, *args, **kwargs):
        if isinstance(path, int) and os.path.samestat(os.fstat(path), policy_info):
            witnessed.append(path)
            return [attribute]
        return real_listxattr(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "listxattr", listxattr)
        status, reply, access = registered_policy_sync(native.manager, native.policy, capsys, "--apply", read_only=True)
    assert status == 1 and reply["error"] == "policy_protection_unsupported"
    assert len(witnessed) == 1 and access == [("open", "."), ("open", "delivery-policy.json")]


@pytest.mark.parametrize("size,registered,code", [(1048576, True, None),
                                                   (1048576, False, "policy_candidate_size_limit"),
                                                   (1048577, True, "policy_size_limit")])
def test_policy_sync_bounds_input_and_candidate_bytes(operator, validation_file, size, registered, code):
    doc = {"policy_version": 2, "boards": {"default": {"mode": "none"}} if registered else {}}
    raw = json.dumps(dict(doc, extension="é"), ensure_ascii=False).encode()
    raw = raw[:-2] + b"x" * (size - len(raw)) + raw[-2:]
    validation_file.write_bytes(raw)
    reply = sync_reply(0 if code is None else 1, "--apply", manager=operator)
    assert (reply.get("error"), reply["state"]) == (code, "unchanged" if code is None else "failed")
    assert validation_file.read_bytes() == raw and set(validation_file.parent.iterdir()) == {validation_file}


def test_policy_sync_report_sample_does_not_limit_apply(operator, validation_file):
    from hermes_cli import kanban_db as kb

    validation_file.write_text('{"policy_version":2,"boards":{}}')
    # Native metadata is sufficient: the handler must not open or need a DB.
    slugs = [f"board-{i:03d}" + "a" * 55 for i in range(130)]
    for slug in reversed(slugs):
        kb.write_board_metadata(slug)
    reply = sync_reply(manager=operator)
    assert reply["missing"] == reply["boards_scanned"] == 131 and reply["omitted"] == 3
    assert reply["proposals"] == [{"board": slug, "mode": "none"} for slug in slugs[:128]]
    assert sync_reply(0, "--apply", manager=operator) == dict(reply, state="applied")
    assert list(json.loads(validation_file.read_bytes())["boards"]) == [*slugs, "default"]


def test_policy_sync_bounds_directory_scan(operator, validation_file):
    from hermes_cli import kanban_db as kb

    raw = b'{"policy_version":2,"boards":{}}'
    validation_file.write_bytes(raw)
    kb.boards_root().mkdir()
    for i in range(513):
        (kb.boards_root() / f"stub-{i}").mkdir()
    assert sync_reply(1, "--apply", manager=operator)["error"] == "inventory_limit"
    assert validation_file.read_bytes() == raw


@pytest.mark.parametrize("fault", ["replace-failure", "replacement", "edit", "inventory-edit", "concurrent-apply",
                                  "directory-sync-failure"])
def test_policy_sync_enforces_commit_boundary(native, monkeypatch, capsys, fault):
    raw = json.dumps(mixed_policy()).encode()
    native.policy.write_bytes(raw)
    original_inode = native.policy.stat().st_ino
    initial_files = set(native.policy.parent.iterdir())
    replacement = native.policy.with_name("competing-edit")
    if fault == "replacement":
        replacement.write_bytes(raw)  # same bytes, different identity
    competing = raw + b"\n"
    real_sync, real_replace = os.fsync, os.replace
    observed = []

    def before_commit(fd):
        real_sync(fd)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            if fault == "directory-sync-failure":
                raise OSError("PRIVATE_DIRECTORY_SYNC")
            return
        if fault == "replacement":
            real_replace(replacement, native.policy)
        elif fault == "edit":
            native.policy.write_bytes(competing)
        elif fault == "inventory-edit":
            native.kb.write_board_metadata(native.board, archived=True)
        elif fault == "concurrent-apply":
            result = sync_reply(1, "--apply")
            assert result["error"] == "policy_sync_busy"
        observed.append("staged")

    def publish(source, destination, **kwargs):
        observed.append("publish")
        if fault == "replace-failure":
            raise PermissionError("PRIVATE_REPLACE_FAILURE")
        real_replace(source, destination, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "fsync", before_commit)
        mp.setattr(os, "replace", publish)
        status, reply, _ = registered_policy_sync(native.manager, native.policy, capsys, "--apply")

    assert set(native.policy.parent.iterdir()) == initial_files
    if fault in {"concurrent-apply", "directory-sync-failure"}:
        assert status == 0 and reply["state"] == "applied" and observed == ["staged", "publish"]
        assert reply.get("warning") == ("policy_directory_sync_failed" if fault == "directory-sync-failure" else None)
        assert set(json.loads(native.policy.read_bytes())["boards"]) == {*mixed_policy()["boards"], "default"}
        assert sync_reply(0, "--apply", manager=native.manager)["state"] == "unchanged"
    elif fault == "replace-failure":
        assert status == 1 and reply["error"] == "policy_write_failed" and observed == ["staged", "publish"]
        assert native.policy.read_bytes() == raw and native.policy.stat().st_ino == original_inode
    else:
        assert status == 1 and reply["error"] == "policy_stale" and observed == ["staged"]
        assert native.policy.read_bytes() == (competing if fault == "edit" else raw)
        assert (native.policy.stat().st_ino == original_inode) is (fault != "replacement")


@pytest.mark.parametrize("diagnostic", ["policy_unreadable", "policy_nesting_limit"])
@pytest.mark.usefixtures("stable_profile")
def test_policy_file_failure_preserves_context(native, diagnostic):
    assert os.getuid() != 0
    run_id = native.claim()
    native.conn.close()
    payload = native.policy.read_bytes()
    mode = native.policy.stat().st_mode
    unreadable = diagnostic == "policy_unreadable"
    if not unreadable:
        # The accelerated JSON decoder can exceed Python's recursion limit.
        # Use much deeper, balanced JSON while staying below the file size cap.
        depth = 250_000
        nested_value = b"[" * depth + b'"PRIVATE_NESTED_CANARY"' + b"]" * depth
        payload = payload[:-1] + b', "nested": ' + nested_value + b"}"
        assert len(payload) < 1024 * 1024
        native.policy.write_bytes(payload)

    attempted = []
    try:
        if unreadable:
            native.policy.chmod(0)
            with pytest.raises(PermissionError):
                native.policy.read_bytes()
        token = AUDIT.set(attempted)
        try:
            policy = native.query("delivery_policy_check")
            context = native.query()
        finally:
            AUDIT.reset(token)
    finally:
        if unreadable:
            native.policy.chmod(mode)

    assert attempted == []
    assert native.policy.read_bytes() == payload
    for result in (policy, context):
        assert result["ok"] is True and result["board"] == native.board, result
        assert result["policy"] == {"state": "invalid", "diagnostics": [diagnostic]}
        assert result["authority"] == "observation_only" and result["effect_clearance"] == "not_established"
        assert str(native.policy) not in json.dumps(result)
    assert context["task_id"] == native.task
    view = context["context"]
    assert (view["phase"], view["actor"], view["run_id"]) == ("builder", "builder", run_id)
    assert view["source"]["repository"] is None


@pytest.mark.parametrize("reviewer,metadata,diagnostic", [
    ("reviewer", {"approved": True, "review_outcome": "approved", "reviewed_commit": OTHER}, "review_artifact_mismatch"),
    ("builder", {"approved": True, "review_outcome": "approved", "reviewed_commit": SHA}, "review_not_independent"),
    ("outsider", {"approved": True, "review_outcome": "approved", "reviewed_commit": SHA}, "reviewer_unauthorized"),
    ("reviewer", {"approved": True, "review_outcome": "approved", "reviewed_commit": SHA, "blocking_findings": ["finding"]}, "review_contradictory"),
])
def test_untrusted_review_is_not_approval(native, reviewer, metadata, diagnostic):
    native.claim()
    native.handoff(reviewer=reviewer)
    native.claim(review=True)
    native.complete(metadata)
    native.conn.close()
    review = native.query()["context"]["review"]
    assert review["state"] == "invalid"
    assert diagnostic in review["diagnostics"]


def test_completion_status_or_prose_is_not_review(native):
    native.claim()
    native.complete({"commit": SHA, "private": "PRIVATE_METADATA_CANARY"})
    native.conn.close()
    result = native.query()["context"]
    assert result["phase"] == "completed"
    assert result["artifact"] == {"kind": "git", "commit": SHA}
    assert result["review"]["state"] == "unknown"


def test_report_identity_and_no_file_read(native):
    report = [{"path": "/nonexistent/report.json", "sha256": "c" * 64}]
    native.claim()
    native.handoff({"artifact_kind": "report", "artifacts": report})
    native.claim(review=True)
    native.complete({"artifact_kind": "report", "reviewed_artifacts": report,
                     "approved": True, "review_outcome": "approved"})
    native.conn.close()
    view = native.query()["context"]
    assert view["artifact"] == {"kind": "report", "artifacts": report}
    assert view["review"]["state"] == "recorded"


SESSION = "PRIVATE_SESSION_CANARY_reviewer"
ABSENT = object()
REPORT = [{"path": "/synthetic/reports/review.md", "sha256": "c" * 64}]
HANDOFFS = {"git": {"commit": SHA}, "report": {"artifact_kind": "report", "artifacts": REPORT}}
VERDICTS = {"git": {"approved": True, "review_outcome": "approved", "reviewed_commit": SHA},
            "report": {"artifact_kind": "report", "reviewed_artifacts": REPORT,
                       "approved": True, "review_outcome": "approved"}}
IDENTITIES = {"git": {"kind": "git", "commit": SHA}, "report": {"kind": "report", "artifacts": REPORT}}


def admit(native, session=SESSION, *, task=None, run_id=None, payload=None):
    """Owner admission through the native event producer the session owner uses."""
    if payload is None:
        payload = {"db": "/synthetic/owner/state.db", "session_id": session,
                   "request_id": "PRIVATE_REQUEST_CANARY", "pid": 1, "birth": 1.0}
    with native.kb.write_txn(native.conn):
        native.kb._append_event(native.conn, task or native.task, "owner_admitted", payload,
                                run_id=native.run if run_id is None else run_id)


def review_with_session(native, kind, worker_session=SESSION, admitted=(SESSION,), reviewer="reviewer"):
    native.claim()
    native.handoff(dict(HANDOFFS[kind]), reviewer=reviewer)
    native.claim(review=True)
    for session in admitted:
        admit(native, session)
    verdict = dict(VERDICTS[kind])
    if worker_session is not ABSENT:
        # The key native workers stamp. Here a non-worker caller supplies it through the
        # native completion API, and a match still results: a match does not prove the source.
        verdict["worker_session_id"] = worker_session
    native.complete(verdict)
    return native.run


@pytest.mark.parametrize("kind", ["git", "report"])
@pytest.mark.parametrize("worker_session,admitted,expected", [
    (SESSION, [SESSION], {"state": "matched"}),
    (SESSION, [SESSION + "_other"], {"state": "mismatched", "diagnostics": ["session_mismatch"]}),
    (SESSION + " ", [SESSION], {"state": "mismatched", "diagnostics": ["session_mismatch"]}),
    (SESSION.replace("reviewer", "REVIEWER"), [SESSION],
     {"state": "mismatched", "diagnostics": ["session_mismatch"]}),
    (ABSENT, [SESSION], {"state": "missing", "diagnostics": ["worker_session_missing"]}),
    # A release without owner admission: still a usable recorded review, binding unproven.
    (SESSION, [], {"state": "missing", "diagnostics": ["admission_missing"]}),
    (ABSENT, [], {"state": "missing", "diagnostics": ["worker_session_missing", "admission_missing"]}),
    (SESSION, [SESSION, SESSION], {"state": "ambiguous", "diagnostics": ["admission_duplicate"]}),
    (SESSION, [SESSION, SESSION + "_other"], {"state": "ambiguous", "diagnostics": ["admission_duplicate"]}),
    ("", [SESSION], {"state": "malformed", "diagnostics": ["worker_session_malformed"]}),
    ("   ", [SESSION], {"state": "malformed", "diagnostics": ["worker_session_malformed"]}),
    ("PRIVATE_SESSION\n", [SESSION], {"state": "malformed", "diagnostics": ["worker_session_malformed"]}),
    (None, [SESSION], {"state": "malformed", "diagnostics": ["worker_session_malformed"]}),
    (7, [], {"state": "malformed", "diagnostics": ["worker_session_malformed", "admission_missing"]}),
    ("", [SESSION, SESSION], {"state": "malformed",
                              "diagnostics": ["worker_session_malformed", "admission_duplicate"]}),
    (SESSION.ljust(512, "x"), [SESSION.ljust(512, "x")], {"state": "matched"}),
    (SESSION.ljust(513, "x"), [SESSION.ljust(513, "x")],
     {"state": "malformed", "diagnostics": ["worker_session_malformed", "admission_malformed"]}),
], ids=["matched", "different", "whitespace", "case", "no-worker-session", "no-admission", "neither",
        "duplicate", "conflicting-duplicate", "blank", "spaces", "control", "null", "non-string",
        "blank-and-duplicate", "512-characters", "513-characters"])
def test_review_session_evidence_is_separate_from_recorded_verdict(native, kind, worker_session,
                                                                   admitted, expected):
    run_id = review_with_session(native, kind, worker_session, admitted)
    native.conn.close()
    result = native.query()
    review = result["context"]["review"]
    # The recorded verdict is unchanged by session evidence; session never grants anything.
    assert review == {"state": "recorded", "run_id": run_id, "reviewer": "reviewer",
                      "artifact": IDENTITIES[kind], "effect_clearance": "not_established",
                      "session": expected}
    assert result["context"]["artifact"] == IDENTITIES[kind]
    assert result["authority"] == "observation_only" and result["effect_clearance"] == "not_established"
    assert native.public_cli() == result


@pytest.mark.parametrize("payload", [{}, {"session_id": ""}, {"session_id": "  "}, {"session_id": 7},
                                     {"session_id": None}, "not-json", "[]", None, "oversized", "nested"],
                         ids=["no-session", "blank", "spaces", "number", "null", "not-json", "array",
                              "sql-null", "oversized", "nested"])
def test_malformed_admission_does_not_hide_recorded_review(native, payload):
    review_with_session(native, "report", admitted=[SESSION])
    if isinstance(payload, dict):
        raw = json.dumps(payload)
    elif payload == "oversized":
        raw = json.dumps({"session_id": SESSION, "padding": "x" * 65536})
    elif payload == "nested":
        # Hosted regression: within the size cap and parseable by some interpreters, so the
        # outcome must come from the declared depth bound, not from a RecursionError.
        depth = 20000
        raw = json.dumps({"session_id": SESSION})[:-1] + ', "nested": ' + "[" * depth + "]" * depth + "}"
        assert len(raw) <= 65536
    else:
        raw = payload
    native.conn.execute("UPDATE task_events SET payload=? WHERE task_id=? AND kind='owner_admitted'",
                        (raw, native.task))
    native.conn.commit()
    native.conn.close()
    review = native.query()["context"]["review"]
    assert review["state"] == "recorded"
    assert review["session"] == {"state": "malformed", "diagnostics": ["admission_malformed"]}


def nested_admission(depth, **fields):
    """A valid admission whose deepest array/object nesting is exactly ``depth`` (the object is 1)."""
    inner = depth - 1
    assert inner >= 1
    return json.dumps({"session_id": SESSION, **fields})[:-1] + ', "nested": ' + "[" * inner + "]" * inner + "}"


@pytest.mark.parametrize("case", ["at-limit", "beyond-limit", "string-brackets", "key-brackets",
                                  "escaped-quote", "escaped-backslash"])
def test_admission_nesting_limit_is_deterministic(native, service, case):
    limit = service.store.MAX_ADMISSION_DEPTH
    assert limit == 32  # documented in README
    raw, depth = {
        "at-limit": (nested_admission(limit), limit),
        "beyond-limit": (nested_admission(limit + 1), limit + 1),
        # Brackets inside strings are text, not structure.
        "string-brackets": (json.dumps({"session_id": SESSION, "note": "[{" * 64}), 1),
        "key-brackets": (json.dumps({"[" * 64: 1, "session_id": SESSION}), 1),
        # An escaped quote does not end the string, so the brackets after it stay text.
        "escaped-quote": (json.dumps({"session_id": SESSION, "note": '"' + "[" * 64}), 1),
        # An escaped backslash does end before the closing quote, so later nesting counts.
        "escaped-backslash": (nested_admission(limit + 1, note="\\"), limit + 1),
    }[case]
    assert service.store.nesting_depth(raw) == depth
    fits = depth <= limit
    review_with_session(native, "report", admitted=[SESSION])
    native.conn.execute("UPDATE task_events SET payload=? WHERE task_id=? AND kind='owner_admitted'",
                        (raw, native.task))
    native.conn.commit()
    native.conn.close()
    result = native.query()
    review = result["context"]["review"]
    assert review["state"] == "recorded" and review["artifact"] == IDENTITIES["report"]
    expected = {"state": "matched"} if fits else {"state": "malformed", "diagnostics": ["admission_malformed"]}
    assert review["session"] == expected
    assert native.public_cli() == result


@pytest.mark.parametrize("count,damaged,expected", [
    (2, (0,), {"state": "malformed", "diagnostics": ["admission_malformed", "admission_duplicate"]}),
    (2, (1,), {"state": "malformed", "diagnostics": ["admission_malformed", "admission_duplicate"]}),
    (2, (0, 1), {"state": "malformed", "diagnostics": ["admission_malformed", "admission_duplicate"]}),
    # Only two admissions are read; a damaged third does not widen the bounded sample.
    (3, (2,), {"state": "ambiguous", "diagnostics": ["admission_duplicate"]}),
], ids=["first-damaged", "second-damaged", "both-damaged", "beyond-sample"])
def test_malformed_and_duplicate_admissions_are_both_reported(native, count, damaged, expected):
    review_with_session(native, "git", admitted=[SESSION] * count)
    events = [row[0] for row in native.conn.execute(
        "SELECT id FROM task_events WHERE task_id=? AND kind='owner_admitted' ORDER BY id", (native.task,))]
    assert len(events) == count
    for index in damaged:
        native.conn.execute("UPDATE task_events SET payload='not-json' WHERE id=?", (events[index],))
    native.conn.commit()
    native.conn.close()
    result = native.query()
    review = result["context"]["review"]
    assert review["state"] == "recorded" and review["artifact"] == IDENTITIES["git"]
    assert review["session"] == expected
    assert native.public_cli() == result


def capped_reply(native, pad):
    """The real registered reply, grown by exactly ``pad`` bytes through policy fields emitted once."""
    profiles = ["reviewer", *(f"cap{index:02d}" + "x" * 59 for index in range(pad // 68))]
    native.write_policy({**git_policy(), "integration_target_ref": "refs/heads/main" + "x" * (pad % 68),
                         "review": {"required": True, "allowed_profiles": profiles}})
    from tools.registry import registry
    raw = registry.dispatch("delivery_context", {"board": native.board, "task_id": native.task},
                            scope=native.manager.scope_key)
    assert "PRIVATE_" not in raw
    result = json.loads(raw)
    assert native.public_cli(status=0 if result["ok"] else 1) == result
    return raw


def encoded(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


@pytest.mark.parametrize("measured,size", [("with_session", 32768), ("with_session", 32769),
                                           ("without_session", 32768), ("without_session", 32769)])
def test_session_evidence_never_displaces_a_fitting_verdict(native, measured, size):
    # Sixteen long report identities appear twice (context and review) and bring the reply near the cap.
    report = [{"path": f"/synthetic/reports/{index:02d}/" + "p" * 839, "sha256": "c" * 64}
              for index in range(16)]
    native.claim()
    native.handoff({"artifact_kind": "report", "artifacts": report})
    native.claim(review=True)
    admit(native)
    native.complete({"artifact_kind": "report", "reviewed_artifacts": report, "approved": True,
                     "review_outcome": "approved", "worker_session_id": SESSION})
    native.conn.close()
    probe = json.loads(capped_reply(native, 0))
    review = probe["context"]["review"]
    assert review["session"] == {"state": "matched"}
    verdict = {key: value for key, value in review.items() if key != "session"}
    session_bytes = len(encoded(review)) - len(encoded(verdict))
    # Grow the reply until it, or the same reply without session evidence, is exactly `size` bytes.
    pad = size - len(encoded(probe)) + (session_bytes if measured == "without_session" else 0)
    assert 0 <= pad < 68 * 31
    raw = capped_reply(native, pad)
    result = json.loads(raw)
    if measured == "without_session" and size == 32769:
        # The cap is unchanged: a verdict that never fitted still does not.
        assert result == {"ok": False, "error": "response_limit"}
        return
    review = result["context"]["review"]
    identity = {"kind": "report", "artifacts": report}
    assert review["state"] == "recorded" and review["artifact"] == identity
    assert result["context"]["artifact"] == identity  # complete identities, never truncated
    if measured == "with_session" and size == 32768:
        assert review["session"] == {"state": "matched"} and len(raw.encode()) == 32768
    else:
        # Documented fallback: session evidence is omitted, the recorded verdict stands.
        assert review == verdict and len(raw.encode()) == (size if measured == "without_session"
                                                           else size - session_bytes)


@pytest.mark.parametrize("elsewhere", ["builder_run", "foreign_task", "task_scoped"])
def test_admission_from_another_run_or_task_never_binds(native, elsewhere):
    native.claim()
    builder_run = native.run
    if elsewhere == "builder_run":
        admit(native)  # a genuine admission, but for the handoff run
    native.handoff(dict(HANDOFFS["git"]))
    native.claim(review=True)
    if elsewhere == "foreign_task":
        admit(native, task=native.foreign)  # same run number on a different task
    elif elsewhere == "task_scoped":
        with native.kb.write_txn(native.conn):
            native.kb._append_event(native.conn, native.task, "owner_admitted", {"session_id": SESSION})
    native.complete({**VERDICTS["git"], "worker_session_id": SESSION})
    assert native.run != builder_run
    native.conn.close()
    review = native.query()["context"]["review"]
    assert review["state"] == "recorded"
    assert review["session"] == {"state": "missing", "diagnostics": ["admission_missing"]}


@pytest.mark.parametrize("kind", ["git", "report"])
@pytest.mark.parametrize("case,state,diagnostic", [
    ("self_review", "invalid", "review_not_independent"),
    ("unauthorized", "invalid", "reviewer_unauthorized"),
    ("not_explicit", "unknown", "explicit_review_missing"),
    ("wrong_artifact", "invalid", "review_artifact_mismatch"),
    ("mixed_verdict", "invalid", "artifact_identity_mixed"),
])
def test_matching_session_never_upgrades_unrecorded_review(native, kind, case, state, diagnostic):
    reviewer = {"self_review": "builder", "unauthorized": "outsider"}.get(case, "reviewer")
    native.claim()
    native.handoff(dict(HANDOFFS[kind]), reviewer=reviewer)
    native.claim(review=True)
    admit(native)
    verdict = {**VERDICTS[kind], "worker_session_id": SESSION}
    if case == "not_explicit":
        verdict.pop("review_outcome")
    elif case == "wrong_artifact" and kind == "git":
        verdict["reviewed_commit"] = OTHER
    elif case == "wrong_artifact":
        verdict["reviewed_artifacts"] = [{"path": "/synthetic/reports/review.md", "sha256": "d" * 64}]
    elif case == "mixed_verdict" and kind == "git":
        verdict["reviewed_artifacts"] = REPORT
    elif case == "mixed_verdict":
        verdict["reviewed_commit"] = SHA
    native.complete(verdict)
    native.conn.close()
    result = native.query()
    review = result["context"]["review"]
    assert review == {"state": state, "diagnostics": [diagnostic]}
    assert native.public_cli() == result


@pytest.mark.parametrize("metadata", [{}, {"commit": "A" * 40}, {"commit": SHA + " "},
                                       {"artifact_kind": "report", "commit": SHA, "artifacts": []},
                                       {"artifact_kind": "report", "artifacts": []}])
def test_no_identity_repair_or_guessed_fallback(native, metadata):
    native.claim()
    native.handoff(metadata)
    native.claim(review=True)
    native.conn.close()
    view = native.query()["context"]
    assert view["artifact"] is None
    assert view["diagnostics"]


def test_changed_successor_does_not_inherit_approval(native):
    native.claim()
    native.handoff()
    native.claim(review=True)
    assert native.kb.request_changes(native.conn, native.task, reason="Synthetic rework", expected_run_id=native.run)[0]
    native.claim()
    native.handoff({"commit": OTHER})
    native.claim(review=True)
    native.complete({"approved": True, "review_outcome": "approved", "reviewed_commit": SHA})
    native.conn.close()
    view = native.query()["context"]
    assert view["artifact"]["commit"] == OTHER
    assert view["review"]["state"] == "invalid"


def test_worker_pin_defaults_and_fences(native, monkeypatch):
    native.claim()
    pin(native, monkeypatch, "builder")
    native.conn.close()
    from tools.registry import registry
    result = json.loads(registry.dispatch("delivery_context", {}, scope=native.manager.scope_key))
    assert result["context"]["phase"] == "builder"
    assert native.query(board="foreign")["error"] == "board_fence"
    assert native.query(task_id="foreign-task")["error"] == "task_fence"
    monkeypatch.setenv("HERMES_PROFILE_NAME", "reviewer")
    assert native.query()["error"] == "worker_actor_mismatch"
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "999999")
    assert native.query()["error"] == "worker_run_stale"


def test_unpinned_explicit_board_and_literal_ids(native, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_BOARD", native.board)
    assert native.query(board=None)["error"] == "board_required"
    for slug in (" project", "Project", "project ", "../project"):
        assert native.query(board=slug)["error"] == "board_required"
    assert native.query(task_id=native.task + " ")["error"] == "task_invalid"
    # Newer stock registries reject extra parameters before calling the plugin.
    assert native.query(database="/foreign.db")["error"] in {
        "invalid_arguments",
        "database: not a parameter of delivery_context. The tool was NOT invoked. "
        "Valid parameters: board, task_id.",
    }
    # Keep the plugin's own strict rejection covered on every supported runtime.
    from tools.registry import registry
    handler = registry.get_entry("delivery_context", scope=native.manager.scope_key).handler
    result = json.loads(handler({"board": native.board, "task_id": native.task, "database": "/foreign.db"}))
    assert result == {"ok": False, "error": "invalid_arguments"}
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "1")
    assert native.query()["error"] == "worker_identity_incomplete"


def test_default_and_named_boards_no_cross_board_fallback(native):
    default = connect(board="default")
    try:
        task = native.kb.create_task(default, title="Synthetic default", assignee="builder", workspace_kind="dir",
                                      workspace_path="/synthetic/default", board="default")
        native.kb.claim_task(default, task)
        default.close()
        result = native.query(board="default", task_id=task)
        assert result["context"]["phase"] == "builder"
        assert result["policy"]["state"] == "unconfigured"
        assert native.query(board="default")["error"] == "task_missing"
    finally:
        default.close()


def test_missing_store_does_not_initialize(native):
    assert native.query(board="missing")["error"] == "store_missing"
    assert not (native.home / "kanban" / "boards" / "missing").exists()


def test_foreign_store_pins_are_refused(native, monkeypatch, tmp_path):
    native.claim()
    pin(native, monkeypatch, "builder")
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "foreign.db"))
    assert native.query()["error"] == "store_fence"
    assert not (tmp_path / "foreign.db").exists()


@pytest.mark.usefixtures("stable_profile")
def test_registered_query_has_no_effect_attempts(native):
    native.claim()
    native.handoff()
    native.claim(review=True)
    admit(native)  # include the bounded admission read in the audited path
    native.complete({"approved": True, "review_outcome": "approved", "reviewed_commit": SHA,
                     "worker_session_id": SESSION})
    filename = Path(native.conn.execute("PRAGMA database_list").fetchone()[2])
    committed = tuple(native.conn.iterdump())
    native.conn.close()
    before = file_bytes(native.home)
    attempted = []
    token = AUDIT.set(attempted)
    try:
        result = native.query()
        policy = native.query("delivery_policy_check")
    finally:
        AUDIT.reset(token)
    assert result["ok"] and result["context"]["review"]["state"] == "recorded" and policy["ok"]
    assert result["context"]["review"]["session"] == {"state": "matched"}
    assert attempted == []
    after = file_bytes(native.home)
    assert non_database_files(after, native.home, filename) == non_database_files(before, native.home, filename)
    assert logical_state(filename) == committed


def file_bytes(root):
    # Closing a raw DB/sidecar fd in the holder process would cancel its locks.
    completed = subprocess.run([sys.executable, "-c", """
import json
from pathlib import Path
import sys
root = Path(sys.argv[1])
print(json.dumps({str(p.relative_to(root)): p.read_bytes().hex()
                  for p in root.rglob("*") if p.is_file()}))
""", str(root)], text=True, capture_output=True, timeout=10)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return json.loads(completed.stdout)


def non_database_files(files, root, filename):
    relative = str(filename.relative_to(root))
    database_files = {relative + suffix for suffix in ("", "-wal", "-shm", "-journal")}
    return {name: value for name, value in files.items() if name not in database_files}


def logical_state(filename):
    with closing(sqlite3.connect(filename.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        return tuple(conn.iterdump())


def probe_write_lock(filename, task_id):
    # A real independent writer must be valid both before and after the query.
    completed = subprocess.run([sys.executable, "-c", """
import json
import os
import sqlite3
import sys
from hermes_cli.sqlite_safe_read import connect_tracked

conn = connect_tracked(sys.argv[1], timeout=0.1, isolation_level=None)
try:
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
            raise
        outcome = "locked"
    else:
        assert conn.execute("UPDATE tasks SET title=? WHERE id=?",
                            ("Synthetic rolled-back probe", sys.argv[2])).rowcount == 1
        outcome = "acquired"
finally:
    conn.rollback()
    conn.close()
print(json.dumps({"pid": os.getpid(), "outcome": outcome}))
""", str(filename), task_id], text=True, capture_output=True, timeout=10)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    result = json.loads(completed.stdout)
    assert result["pid"] != os.getpid()
    return result["outcome"]


@pytest.mark.parametrize("name", ["delivery_context", "delivery_policy_check"])
@pytest.mark.parametrize("owner", ["tracked", "plain"])
@pytest.mark.parametrize("mode", ["wal", "delete"])
def test_query_preserves_same_process_write_lock(native, monkeypatch, name, owner, mode):
    if mode == "delete":
        assert native.conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    native.claim()
    pin(native, monkeypatch, "builder")
    filename = Path(native.conn.execute("PRAGMA database_list").fetchone()[2])
    if owner == "plain":
        native.conn.close()
        assert not has_live_connection(filename), "a tracked pin would hide the entirely plain topology"
        native.conn = sqlite3.connect(filename)
    assert has_live_connection(filename) == (owner == "tracked")
    committed = tuple(native.conn.iterdump())
    native.conn.execute("BEGIN IMMEDIATE")
    try:
        native.conn.execute("UPDATE tasks SET title=? WHERE id=?", ("Synthetic pending write", native.task))
        before = probe_write_lock(filename, native.task)
        assert before == "locked", "the original transaction did not exclude a valid writer"
        result = native.query(name)
        assert native.conn.in_transaction, "the query ended the original holder's transaction"
        assert native.conn.execute("SELECT title FROM tasks WHERE id=?", (native.task,)).fetchone()[0] == "Synthetic pending write"
        after = probe_write_lock(filename, native.task)
    finally:
        native.conn.rollback()
    released = probe_write_lock(filename, native.task)
    assert (before, after, released) == ("locked", "locked", "acquired")
    assert tuple(native.conn.iterdump()) == committed
    assert has_live_connection(filename) == (owner == "tracked")
    assert result["ok"], result
    if name == "delivery_context":
        assert result["context"]["phase"] == "builder"
        assert result["context"]["run_id"] == native.run


@pytest.mark.parametrize("mode", ["wal", "delete"])
@pytest.mark.parametrize("name", ["delivery_context", "delivery_policy_check"])
@pytest.mark.usefixtures("stable_profile")
def test_first_query_preserves_closed_store(native, monkeypatch, mode, name):
    if mode == "delete":
        assert native.conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    native.claim()
    pin(native, monkeypatch, "builder")
    filename = Path(native.conn.execute("PRAGMA database_list").fetchone()[2])
    committed = tuple(native.conn.iterdump())
    native.conn.close()
    assert filename.read_bytes()[18:20] == (b"\x02\x02" if mode == "wal" else b"\x01\x01")
    assert not filename.with_name(filename.name + "-wal").exists()
    assert not filename.with_name(filename.name + "-shm").exists()
    # No priming query: both membership and bytes precede the first public read.
    paths, before = set(native.home.rglob("*")), file_bytes(native.home)
    attempted = []
    token = AUDIT.set(attempted)
    try:
        result = native.query(name)
    finally:
        AUDIT.reset(token)
    assert result["ok"], result
    assert attempted == []
    after = file_bytes(native.home)
    assert non_database_files(after, native.home, filename) == non_database_files(before, native.home, filename)
    if mode == "delete":
        assert set(native.home.rglob("*")) == paths and after == before
    assert logical_state(filename) == committed
    view = native.query()["context"]
    assert view["phase"] == "builder" and view["run_id"] == native.run


@pytest.mark.parametrize("kind", ["unreadable", "short", "invalid_format"])
def test_unavailable_store_does_not_guess_or_repair(native, kind):
    assert native.conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    native.claim()
    filename = Path(native.conn.execute("PRAGMA database_list").fetchone()[2])
    native.conn.close()
    if kind == "short":
        filename.write_bytes(filename.read_bytes()[:19])
    elif kind == "invalid_format":
        original = filename.read_bytes()
        filename.write_bytes(b"not a database!!" + original[16:])
    paths, before = set(native.home.rglob("*")), file_bytes(native.home)
    mode = filename.stat().st_mode
    if kind == "unreadable":
        filename.chmod(0)
    try:
        result = native.query()
    finally:
        filename.chmod(mode)
    assert result == {"ok": False, "error": "native_store_unavailable"}
    assert set(native.home.rglob("*")) == paths
    assert file_bytes(native.home) == before


@pytest.mark.parametrize("table,column", [
    ("tasks", "branch_name"), ("task_runs", "metadata"), ("task_events", "payload"),
])
@pytest.mark.usefixtures("stable_profile")
def test_unsupported_required_column_is_distinct(native, table, column):
    assert native.conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    native.claim()
    # Keep a real native store; vary only one required column's name.
    native.conn.execute(f"ALTER TABLE {table} RENAME COLUMN {column} TO private_renamed_column")
    native.conn.commit()
    native.conn.close()
    paths, before = set(native.home.rglob("*")), file_bytes(native.home)
    attempted = []
    token = AUDIT.set(attempted)
    try:
        result = native.query()
    finally:
        AUDIT.reset(token)
    assert attempted == []
    assert set(native.home.rglob("*")) == paths and file_bytes(native.home) == before
    assert result == {"ok": False, "error": "store_schema_unsupported"}
    assert native.public_cli(status=1) == result


@pytest.mark.parametrize("table", ["tasks", "task_runs", "task_events"])
def test_missing_required_table_is_unsupported(native, table):
    assert native.conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    native.claim()
    native.conn.execute(f"ALTER TABLE {table} RENAME TO private_unrelated_table")
    native.conn.commit()
    native.conn.close()
    before = file_bytes(native.home)
    assert native.query() == {"ok": False, "error": "store_schema_unsupported"}
    assert file_bytes(native.home) == before


@pytest.mark.parametrize("column,compatible", [("TASK_ID", True), ("tas\u212a_id", False)])
@pytest.mark.usefixtures("stable_profile")
def test_required_columns_follow_sqlite_ascii_case_rules(native, monkeypatch, column, compatible):
    assert native.conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    native.claim()
    pin(native, monkeypatch, "builder")
    expected_context = native.query()
    expected_policy = native.query("delivery_policy_check")
    assert expected_context["ok"] and expected_context["context"]["run_id"] == native.run
    assert expected_policy["ok"] and expected_policy["policy"]["state"] == "valid"
    # task_id is filtered, not projected: ASCII case changes remain readable.
    # The Kelvin sign folds to ASCII k in Python, but is distinct in SQLite.
    native.conn.execute(f'ALTER TABLE task_runs RENAME COLUMN task_id TO "{column}"')
    native.conn.commit()
    native.conn.close()
    paths, before = set(native.home.rglob("*")), file_bytes(native.home)
    attempted = []
    token = AUDIT.set(attempted)
    try:
        result = native.query()
        policy = native.query("delivery_policy_check")
    finally:
        AUDIT.reset(token)
    assert attempted == []
    assert set(native.home.rglob("*")) == paths and file_bytes(native.home) == before
    if compatible:
        assert result == expected_context
        assert policy == expected_policy
    else:
        assert result == policy == {"ok": False, "error": "store_schema_unsupported"}
    assert native.public_cli(status=0 if compatible else 1) == result


@pytest.mark.parametrize("table,columns", [
    ("tasks", ("id", "status", "assignee", "current_run_id", "workspace_kind", "workspace_path", "branch_name")),
    ("task_runs", ("id", "task_id", "profile", "status", "outcome", "started_at", "ended_at", "metadata")),
    ("task_events", ("id", "task_id", "run_id", "kind", "payload")),
])
@pytest.mark.parametrize("stage", ["builder", "completed"])
@pytest.mark.usefixtures("stable_profile")
def test_projected_column_case_preserves_public_output(native, monkeypatch, table, columns, stage):
    assert native.conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    native.claim()
    if stage == "completed":
        native.handoff()
        native.claim(review=True)
        native.complete()
    expected = native.query()
    assert expected["ok"] and expected["context"]["phase"] == stage
    assert expected["context"]["run_id"] == native.run
    assert expected["context"]["review"]["state"] == ("recorded" if stage == "completed" else "not_recorded")
    expected_results = [expected]
    if stage == "builder":
        with monkeypatch.context() as pinned:
            pin(native, pinned, "builder")
            assert native.query() == expected
            policy = native.query("delivery_policy_check")
            assert policy["ok"] and policy["policy"]["state"] == "valid"
            expected_results.extend([expected, policy])
    # Unlike the filtered TASK_ID contrast, these include every returned column.
    # Rename only after the real producer has finished its lifecycle writes.
    for column in columns:
        native.conn.execute(f'ALTER TABLE {table} RENAME COLUMN {column} TO "{column.upper()}"')
    native.conn.commit()
    native.conn.close()
    paths, before = set(native.home.rglob("*")), file_bytes(native.home)
    attempted = []
    token = AUDIT.set(attempted)
    try:
        results = [native.query()]
        if stage == "builder":
            with monkeypatch.context() as pinned:
                pin(native, pinned, "builder")
                results.extend([native.query(), native.query("delivery_policy_check")])
    finally:
        AUDIT.reset(token)
    assert attempted == []
    assert set(native.home.rglob("*")) == paths and file_bytes(native.home) == before
    assert results == expected_results
    assert native.public_cli() == expected


def test_compatible_schema_is_not_a_release_fingerprint(native):
    native.claim()
    native.conn.execute("CREATE TABLE unrelated_extension (private_value TEXT)")
    native.conn.execute("ALTER TABLE task_runs ADD COLUMN unrelated_extension TEXT")
    native.conn.execute("ALTER TABLE tasks RENAME COLUMN title TO unused_title")
    native.conn.execute("PRAGMA user_version=123")
    native.conn.commit()
    result = native.query()
    assert result["ok"] and result["context"]["phase"] == "builder", result


def test_policy_schema_requirements_follow_actual_reads(native, monkeypatch):
    native.claim()
    native.conn.execute("ALTER TABLE task_events RENAME TO private_unrelated_table")
    native.conn.execute("ALTER TABLE task_runs RENAME COLUMN metadata TO unused_metadata")
    native.conn.execute("ALTER TABLE task_runs RENAME COLUMN started_at TO unused_started_at")
    native.conn.commit()
    # Unpinned policy reads do not need even an existing board database.
    assert native.query("delivery_policy_check", board="missing")["ok"]
    assert not (native.home / "kanban" / "boards" / "missing").exists()
    assert native.query("delivery_policy_check")["policy"]["state"] == "valid"
    pin(native, monkeypatch, "builder")
    assert native.query("delivery_policy_check")["policy"]["state"] == "valid"
    assert native.query() == {"ok": False, "error": "store_schema_unsupported"}
    # Pinned policy still validates the columns used for worker identity.
    native.conn.execute("ALTER TABLE task_runs RENAME COLUMN profile TO unused_profile")
    native.conn.commit()
    assert native.query("delivery_policy_check") == {"ok": False, "error": "store_schema_unsupported"}


def test_locked_store_is_unavailable_not_unsupported(native):
    assert native.conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    native.claim()
    native.conn.execute("BEGIN EXCLUSIVE")
    try:
        assert native.query() == {"ok": False, "error": "native_store_unavailable"}
    finally:
        native.conn.rollback()
    assert native.query()["context"]["phase"] == "builder"


def test_live_wal_reads_committed_wal_only_state(native):
    assert native.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert native.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    filename = Path(native.conn.execute("PRAGMA database_list").fetchone()[2])
    main_before = file_bytes(filename.parent)[filename.name]
    # An actual reader pins the pre-claim snapshot while the native writer commits.
    reader = connect_tracked(filename)
    try:
        reader.execute("BEGIN")
        old_status = reader.execute("SELECT status FROM tasks WHERE id=?", (native.task,)).fetchone()[0]
        assert old_status != "running"
        native.claim()
        wal = filename.with_name(filename.name + "-wal")
        shm = filename.with_name(filename.name + "-shm")
        assert wal.is_file() and shm.is_file() and wal.stat().st_size > 32
        before = file_bytes(filename.parent)
        assert before[filename.name] == main_before
        committed = tuple(native.conn.iterdump())
        paths = set(filename.parent.iterdir())
        result = native.query()
        assert result["ok"] and result["context"]["phase"] == "builder", result
        assert result["context"]["run_id"] == native.run
        assert reader.execute("SELECT status FROM tasks WHERE id=?", (native.task,)).fetchone()[0] == old_status
        after = file_bytes(filename.parent)
        assert after[filename.name] == main_before and after[wal.name] == before[wal.name]
        assert tuple(native.conn.iterdump()) == committed
        assert set(filename.parent.iterdir()) == paths
    finally:
        reader.close()


@pytest.mark.parametrize("remaining", ["wal", "shm"])
def test_partial_wal_sidecars_preserve_committed_state(native, remaining):
    assert native.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    native.claim()
    committed = tuple(native.conn.iterdump())
    filename = Path(native.conn.execute("PRAGMA database_list").fetchone()[2])
    sidecars = {kind: filename.with_name(filename.name + "-" + kind) for kind in ("wal", "shm")}
    retained = bytes.fromhex(file_bytes(filename.parent)[sidecars[remaining].name])
    native.conn.close()
    assert all(not path.exists() for path in sidecars.values())
    # Re-create one native-produced sidecar only after the owned writer closes.
    sidecars[remaining].write_bytes(retained)
    before = file_bytes(native.home)
    result = native.query()
    assert result["ok"] and result["context"]["run_id"] == native.run, result
    after = file_bytes(native.home)
    assert non_database_files(after, native.home, filename) == non_database_files(before, native.home, filename)
    assert logical_state(filename) == committed


@pytest.mark.parametrize("name", ["delivery_context", "delivery_policy_check"])
def test_wal_only_native_claim_is_not_lost(native, monkeypatch, name):
    filename = Path(native.conn.execute("PRAGMA database_list").fetchone()[2])
    native.conn.close()
    main_before = file_bytes(filename.parent)[filename.name]
    # Abnormal producer exit retains a committed native claim only in the WAL.
    # No parent SQLite read may prime recovery or manufacture sidecars first.
    completed = subprocess.run([sys.executable, "-c", """
import json
import os
import sys
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect

conn = connect(board=sys.argv[1])
assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
task = kb.claim_task(conn, sys.argv[2])
assert task is not None
print(json.dumps({"run_id": task.current_run_id, "dump": list(conn.iterdump())}), flush=True)
os._exit(0)
""", native.board, native.task], text=True, capture_output=True, timeout=30)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    produced = json.loads(completed.stdout)
    native.run = produced["run_id"]
    pin(native, monkeypatch, "builder")
    assert file_bytes(filename.parent)[filename.name] == main_before
    wal, shm = (filename.with_name(filename.name + suffix) for suffix in ("-wal", "-shm"))
    assert wal.stat().st_size > 32 and shm.is_file()
    shm.unlink()  # Synthetic partial state, only after the producer has exited.
    before = file_bytes(native.home)
    assert not shm.exists() and not has_live_connection(filename)
    result = native.query(name)
    assert result["ok"], result
    after = file_bytes(native.home)
    assert non_database_files(after, native.home, filename) == non_database_files(before, native.home, filename)
    assert logical_state(filename) == tuple(produced["dump"])
    view = native.query()["context"]
    assert view["phase"] == "builder" and view["run_id"] == native.run


@pytest.mark.parametrize("damage", ["healthy", "frame", "header"])
@pytest.mark.parametrize("name", ["delivery_context", "delivery_policy_check"])
def test_wal_recovered_snapshot_does_not_certify_complete_history(native, monkeypatch, capsys, damage, name):
    filename = Path(native.conn.execute("PRAGMA database_list").fetchone()[2])
    original_tasks = {row[0] for row in native.conn.execute("SELECT id FROM tasks")}
    main_state = tuple(native.conn.iterdump())
    native.conn.close()
    main_before = file_bytes(filename.parent)[filename.name]
    # Unlike the claim-only fixture, this task, run and event never reach main.
    # A genuine native writer exits without close/checkpoint, then is retired.
    completed = subprocess.run([sys.executable, "-c", """
import json
import os
import sys
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect

conn = connect(board=sys.argv[1])
assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
task_id = kb.create_task(conn, title="PRIVATE_WAL_ONLY_TASK_CANARY", assignee="builder",
                         workspace_kind="dir", workspace_path="/synthetic/wal-only", board=sys.argv[1])
task = kb.claim_task(conn, task_id)
assert task is not None and task.status == "running"
run_id = task.current_run_id
assert conn.execute("SELECT task_id FROM task_runs WHERE id=?", (run_id,)).fetchone()[0] == task_id
assert conn.execute("SELECT run_id FROM task_events WHERE task_id=? AND kind='claimed'",
                    (task_id,)).fetchone()[0] == run_id
print(json.dumps({"task_id": task_id, "run_id": run_id, "dump": list(conn.iterdump())}), flush=True)
os._exit(0)
""", native.board], text=True, capture_output=True, timeout=30)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    produced = json.loads(completed.stdout)
    native.task, native.run = produced["task_id"], produced["run_id"]
    assert native.task not in original_tasks
    assert tuple(produced["dump"]) != main_state
    pin(native, monkeypatch, "builder")
    assert not has_live_connection(filename)
    wal, shm = (filename.with_name(filename.name + suffix) for suffix in ("-wal", "-shm"))
    assert wal.stat().st_size > 56 and shm.is_file()
    assert file_bytes(filename.parent)[filename.name] == main_before
    # Synthetic fixture mutation only: the producer has exited and all owned
    # connections are closed. No raw descriptor is opened by product queries.
    if damage != "healthy":
        damaged = bytearray(wal.read_bytes())
        offset = 56 if damage == "frame" else 0  # First frame payload or WAL magic.
        damaged[offset] ^= 1
        wal.write_bytes(damaged)
    shm.unlink()
    before = file_bytes(native.home)
    assert not shm.exists()
    result = native.query(name)  # FIRST read: no diagnostic may prime recovery.
    with closing(connect_tracked(filename.as_uri() + "?mode=ro", tracking_path=filename,
                                 uri=True, timeout=1)) as conn:
        conn.execute("PRAGMA query_only=ON")
        budget = iter(range(2000))
        conn.set_progress_handler(lambda: 0 if next(budget, None) is not None else 1, 1000)
        conn.execute("BEGIN")
        checks = {check: [row[0] for row in conn.execute("PRAGMA " + check)]
                  for check in ("quick_check", "integrity_check")}
        visible = conn.execute("SELECT id FROM tasks WHERE id=?", (native.task,)).fetchone() is not None
        recovered = tuple(conn.iterdump())
    after = file_bytes(native.home)
    assert after[str(filename.relative_to(native.home))] == main_before
    assert after[str(wal.relative_to(native.home))] == before[str(wal.relative_to(native.home))]
    assert non_database_files(after, native.home, filename) == non_database_files(before, native.home, filename)
    with capsys.disabled():
        print(f"\nWAL recovered-snapshot limitation: handler={name}, damage={damage}, result={result}, "
              f"task_visible={visible}, checks={checks}, "
              f"equals_known_committed={recovered == tuple(produced['dump'])}, "
              f"equals_preproducer_main={recovered == main_state}")
    assert checks == {"quick_check": ["ok"], "integrity_check": ["ok"]}
    if damage == "healthy":
        assert visible and recovered == tuple(produced["dump"])
        assert result["ok"], result
        view = native.query()["context"]
        assert view["phase"] == "builder" and view["run_id"] == native.run
    else:
        # SQLite can expose the older main snapshot despite known committed WAL
        # history. This pins the documented limitation, not corruption detection:
        # task_missing and passing integrity checks cannot certify completeness.
        assert not visible and recovered == main_state
        assert recovered != tuple(produced["dump"])
        assert result == {"ok": False, "error": "task_missing"}


def test_closed_wal_requires_bookkeeping_permissions(native):
    native.claim()
    filename = Path(native.conn.execute("PRAGMA database_list").fetchone()[2])
    committed = tuple(native.conn.iterdump())
    native.conn.close()
    assert not filename.with_name(filename.name + "-wal").exists()
    assert not filename.with_name(filename.name + "-shm").exists()
    before = file_bytes(native.home)
    file_mode, directory_mode = filename.stat().st_mode, filename.parent.stat().st_mode
    try:
        filename.chmod(0o444)
        filename.parent.chmod(0o555)
        result = native.query()
        assert result == {"ok": False, "error": "native_store_unavailable"}
        assert file_bytes(native.home) == before
    finally:
        filename.parent.chmod(directory_mode)
        filename.chmod(file_mode)
    assert native.query()["context"]["phase"] == "builder"
    assert logical_state(filename) == committed


@pytest.mark.parametrize("name", ["delivery_policy_check", "delivery_context"])
def test_symlink_policy_is_refused_with_valid_native_state(native, name):
    native.claim()
    native.conn.close()
    assert native.query(name)["ok"]
    target = native.policy.with_name("retained-policy.json")
    native.policy.rename(target)
    native.policy.symlink_to(target)
    before = file_bytes(native.home)
    assert native.query(name) == {"ok": False, "error": "policy_path_fence"}
    assert native.policy.is_symlink() and file_bytes(native.home) == before


@pytest.mark.parametrize("linked", ["database", "board"])
def test_symlink_board_is_refused_with_valid_native_state(native, linked):
    native.claim()
    filename = Path(native.conn.execute("PRAGMA database_list").fetchone()[2])
    native.conn.close()
    assert native.query()["ok"]
    original = filename if linked == "database" else filename.parent
    target = original.with_name("retained-" + original.name)
    original.rename(target)
    original.symlink_to(target, target_is_directory=linked == "board")
    before = file_bytes(native.home)
    assert native.query() == {"ok": False, "error": "store_fence"}
    assert original.is_symlink() and file_bytes(native.home) == before


@pytest.mark.parametrize("kind", ["fifo", "directory"])
def test_nonregular_policy_is_refused_promptly(native, kind):
    assert native.query("delivery_policy_check")["policy"]["state"] == "valid"
    native.policy.unlink()
    if kind == "fifo":
        os.mkfifo(native.policy)
    else:
        native.policy.mkdir()
    mode = native.policy.stat().st_mode
    expired = []

    def deadline(signum, frame):
        expired.append(True)
        raise TimeoutError("policy query exceeded deadline")

    # Bound the registered handler, excluding unrelated native CLI startup time.
    previous = signal.signal(signal.SIGALRM, deadline)
    signal.setitimer(signal.ITIMER_REAL, 3)
    try:
        result = native.query("delivery_policy_check")
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    assert not expired, "policy query blocked until its deadline"
    assert result["ok"]
    assert result["policy"] == {"state": "invalid", "diagnostics": ["policy_not_regular"]}
    assert native.policy.stat().st_mode == mode


def test_profile_allowlist_and_bound_home(native, monkeypatch, tmp_path):
    import hermes_yaml as yaml
    config_path = native.home / "config.yaml"
    config = yaml.safe_load(config_path.read_text())
    entry = config["plugins"].setdefault("entries", {}).setdefault("kanban-delivery", {})
    entry["settings"] = {"allowed_boards": ["default"]}
    config_path.write_text(yaml.safe_dump(config))
    assert native.query()["error"] == "profile_board_fence"
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override
    token = set_hermes_home_override(tmp_path / "foreign-profile")
    try:
        result = native.query()
        assert result.get("error") in {"profile_fence", "Unknown tool: delivery_context"}, result
    finally:
        reset_hermes_home_override(token)


def test_event_tail_does_not_hide_claim(native):
    native.claim()
    # Genuine native events exceed kanban_show's event tail, without hiding claim.
    for index in range(60):
        native.kb.add_comment(native.conn, native.task, author="builder", body="PRIVATE_COMMENT_CANARY")
    native.conn.close()
    assert native.query()["context"]["phase"] == "builder"


def test_native_manual_completion_has_incomplete_claim_history(native):
    assert native.kb.complete_task(native.conn, native.task, summary="Synthetic operator completion",
                                    metadata={"commit": SHA})
    native.conn.close()
    view = native.query()["context"]
    assert view["artifact"] is None
    assert "completion_provenance_missing" in view["diagnostics"]
    assert view["review"]["state"] == "unknown"


@pytest.fixture
def service(native):
    """Use the registered plugin's modules, not a second source import."""
    from tools.registry import registry
    entry = registry.get_entry("delivery_context", scope=native.manager.scope_key)
    assert entry is not None
    return sys.modules[entry.handler.__module__]


@pytest.mark.parametrize("segment", [".", ".."])
def test_report_path_segments(native, segment):
    native.claim()
    native.handoff({"artifact_kind": "report", "artifacts": [
        {"path": f"/reports/{segment}/result.json", "sha256": "c" * 64}]})
    native.claim(review=True)
    view = native.query()["context"]
    assert view["artifact"] is None
    assert view["diagnostics"] == ["report_identity_invalid"]


@pytest.mark.parametrize("control", ["\n", "\x00", "\x7f"])
def test_report_path_control_characters(native, control):
    native.claim()
    native.handoff({"artifact_kind": "report", "artifacts": [
        {"path": f"/reports/result{control}.json", "sha256": "c" * 64}]})
    native.claim(review=True)
    view = native.query()["context"]
    assert view["artifact"] is None
    assert view["diagnostics"] == ["report_identity_invalid"]


@pytest.mark.parametrize("count", [16, 17])
def test_report_count_boundary(native, count):
    reports = [{"path": f"/reports/{i}.json", "sha256": "c" * 64} for i in range(count)]
    native.claim()
    native.handoff({"artifact_kind": "report", "artifacts": reports})
    native.claim(review=True)
    view = native.query()["context"]
    if count == 16:
        assert view["artifact"] == {"kind": "report", "artifacts": reports}
        assert view["diagnostics"] == []
    else:
        assert view["artifact"] is None
        assert view["diagnostics"] == ["report_identity_invalid"]


@pytest.mark.parametrize("size", [1048576, 1048577])
def test_policy_byte_boundary(native, size):
    # Valid JSON padding, including a multibyte character: cap counts file bytes.
    # Put padding inside an ignored top-level field.
    policy = json.loads(native.policy.read_text())
    policy["padding"] = "é"
    raw = json.dumps(policy, ensure_ascii=False).encode()
    raw += b" " * (size - len(raw))
    assert len(raw) == size
    native.policy.write_bytes(raw)
    result = native.query("delivery_policy_check")["policy"]
    if size == 1048576:
        assert result["state"] == "valid"
    else:
        assert result == {"state": "invalid", "diagnostics": ["policy_size_limit"]}


@pytest.mark.parametrize("size", [32768, 32769])
def test_response_encoded_byte_boundary(native, service, monkeypatch, size):
    # Isolate the final application envelope; do not replace its JSON encoder.
    queries = service.Queries(native_context=None)
    response = {"ok": True, "padding": "é\n"}
    overhead = len(json.dumps(response, ensure_ascii=False).encode("utf-8"))
    response["padding"] += "x" * (size - overhead)
    assert len(json.dumps(response, ensure_ascii=False).encode("utf-8")) == size
    monkeypatch.setattr(queries, "_query", lambda *args: response)
    result = queries.query("delivery_context", {})
    assert result == (response if size == 32768 else {"ok": False, "error": "response_limit"})


@pytest.mark.parametrize("count", [512, 513])
def test_event_count_boundary(native, service, count):
    native.claim()
    # Clone native-produced events to isolate the event cap from the 128-run cap.
    row = dict(native.conn.execute("SELECT * FROM task_events WHERE task_id=? AND kind='claimed'",
                                   (native.task,)).fetchone())
    row.pop("id")
    columns = ",".join(row)
    placeholders = ",".join("?" for _ in row)
    current = native.conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='claimed'",
                                  (native.task,)).fetchone()[0]
    native.conn.executemany(f"INSERT INTO task_events ({columns}) VALUES ({placeholders})",
                           [tuple(row.values())] * (count - current))
    native.conn.commit()
    if count == 512:
        runs, events = service.store.history(native.conn, native.task)
        assert len(runs) == 1 and len(events) == 512
    else:
        with pytest.raises(service.QueryError, match="^history_limit$"):
            service.store.history(native.conn, native.task)


@pytest.mark.parametrize("field", ["metadata", "payload"])
@pytest.mark.parametrize("size", [65536, 65537])
def test_native_field_character_boundary(native, service, field, size):
    native.claim()
    # SQLite length(TEXT) and object_json count characters, not UTF-8 bytes.
    raw = json.dumps({"padding": "é"}, ensure_ascii=False)
    raw = raw[:-1] + " " * (size - len(raw)) + "}"
    assert len(raw) == size and len(raw.encode()) > size
    table = "task_runs" if field == "metadata" else "task_events"
    native.conn.execute(f"UPDATE {table} SET {field}=? WHERE task_id=?", (raw, native.task))
    native.conn.commit()
    if size == 65536:
        runs, events = service.store.history(native.conn, native.task)
        rows = runs if field == "metadata" else events
        assert rows and all(row[field] == {"padding": "é"} for row in rows)
    else:
        with pytest.raises(service.QueryError, match="^native_metadata_unavailable$"):
            service.store.history(native.conn, native.task)


@pytest.mark.parametrize("size", [65536, 65537])
def test_object_json_character_boundary(service, size):
    raw = '{"padding":"é"}' + " " * (size - len('{"padding":"é"}'))
    values = sys.modules[service.store.object_json.__module__]
    if size == 65536:
        assert values.object_json(raw) == {"padding": "é"}
    else:
        with pytest.raises(service.QueryError, match="^native_metadata_unavailable$"):
            values.object_json(raw)


def test_snapshot_query_only(native, service):
    filename = Path(native.conn.execute("PRAGMA database_list").fetchone()[2])
    with service.store.snapshot(filename) as conn:
        # mode=ro already blocks disk writes; observe this independent defense.
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1


def test_snapshot_work_budget(native, service):
    filename = Path(native.conn.execute("PRAGMA database_list").fetchone()[2])
    with service.store.snapshot(filename) as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="^interrupted$"):
            conn.execute("WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL SELECT x+1 FROM n WHERE x<1000000) "
                         "SELECT sum(x) FROM n").fetchone()


def test_kanban_home_override_fence(native, monkeypatch, tmp_path):
    assert native.query("delivery_policy_check")["policy"]["state"] == "valid"
    foreign = tmp_path / "foreign-home"
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(foreign))
    assert native.query("delivery_policy_check") == {"ok": False, "error": "store_fence"}
    assert not foreign.exists()


@pytest.mark.parametrize("raw", ["01", "+1", "1 ", "١", "0", "1234567890123456789"])
def test_worker_run_id_format(native, monkeypatch, raw):
    native.claim()
    pin(native, monkeypatch, "builder")
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", raw)
    assert native.query() == {"ok": False, "error": "worker_identity_incomplete"}


def test_worker_stale_existing_run(native, monkeypatch):
    native.claim()
    pin(native, monkeypatch, "builder")
    assert native.query()["ok"]
    # Isolate task/run binding: the genuine run remains otherwise current,
    # running and owned by this actor, so the actor check cannot mask this guard.
    native.conn.execute("UPDATE tasks SET current_run_id=NULL WHERE id=?", (native.task,))
    native.conn.commit()
    assert native.query() == {"ok": False, "error": "worker_run_stale"}


@pytest.mark.parametrize("field", ["host", "user"])
@pytest.mark.parametrize("whitespace", [" ", "\u00a0"])
def test_ssh_whitespace(native, field, whitespace):
    config = git_policy("ssh")
    config["ssh"][field] += whitespace + "suffix"
    native.write_policy(config)
    assert native.query("delivery_policy_check")["policy"] == {
        "state": "invalid", "diagnostics": ["ssh_invalid"]}


@pytest.mark.parametrize("ref", ["refs/heads/main.lock", "refs/heads/topic.lock/main"])
def test_lock_ref_components(native, ref):
    config = git_policy()
    config["integration_target_ref"] = ref
    native.write_policy(config)
    assert native.query("delivery_policy_check")["policy"] == {
        "state": "invalid", "diagnostics": ["integration_target_ref_invalid"]}


def test_effect_prose_is_unknown(native):
    config = git_policy()
    config.update(push="PRIVATE_EFFECT_PROSE_CANARY", deployment="allowed")
    native.write_policy(config)
    effects = native.query("delivery_policy_check")["policy"]["config"]["effects"]
    assert effects == {"push": "unknown", "deployment": "allowed", "restart": "unknown", "live_evaluation": "unknown"}


@pytest.mark.parametrize("version", [True, False, 2.0, "2", None])
def test_policy_version_requires_integer(native, version):
    policy = json.loads(native.policy.read_text())
    policy["policy_version"] = version
    native.policy.write_text(json.dumps(policy))
    assert native.query("delivery_policy_check")["policy"] == {
        "state": "invalid", "diagnostics": ["policy_version_invalid"]}


def test_stale_handoff_after_return(native, service):
    native.claim()
    native.handoff()
    native.claim(review=True)
    assert native.kb.request_changes(native.conn, native.task, reason="Synthetic rework", expected_run_id=native.run)[0]
    runs, events = service.store.history(native.conn, native.task)
    # No new handoff exists after this real native return. Test the selector
    # directly, since the public phase already withholds a returned artifact.
    with pytest.raises(service.QueryError, match="^handoff_stale$"):
        service.context.handoff_before(runs, events, native.run + 1)


@pytest.mark.parametrize("claimed", [False, True])
def test_returned_builder_requires_matching_implementer(native, claimed):
    native.claim()
    native.handoff()
    native.claim(review=True)
    assert native.kb.request_changes(native.conn, native.task, reason="Synthetic rework", expected_run_id=native.run)[0]
    # Corrupt only attribution in otherwise genuine return evidence.
    row = native.conn.execute("SELECT id,payload FROM task_events WHERE task_id=? AND kind='changes_requested'",
                              (native.task,)).fetchone()
    payload = json.loads(row["payload"])
    payload["implementer"] = "outsider"
    native.conn.execute("UPDATE task_events SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
    native.conn.commit()
    if claimed:
        native.claim()
    view = native.query()["context"]
    assert view["phase"] == "unknown"
    assert view["diagnostics"] == ["return_provenance_missing" if claimed else "phase_evidence_incomplete"]


@pytest.mark.parametrize("approved", [1, "true", False, None])
def test_review_approved_is_literal_true(native, approved):
    native.claim()
    native.handoff()
    native.claim(review=True)
    native.complete({"approved": approved, "review_outcome": "approved", "reviewed_commit": SHA})
    review = native.query()["context"]["review"]
    assert review == {"state": "unknown", "diagnostics": ["explicit_review_missing"]}


@pytest.mark.parametrize("operation", ["context", "policy-check"])
def test_cli_error_exit_one(native, operation):
    result = cli("delivery", operation, "--board", "../project", check=False)
    assert result.returncode == 1, result.stdout + result.stderr
    assert json.loads(result.stdout) == {"ok": False, "error": "board_required"}


def test_bounded_native_history(native):
    native.claim()
    for index in range(64):
        native.handoff()
        native.claim(review=True)
        assert native.kb.request_changes(native.conn, native.task, reason="Synthetic rework", expected_run_id=native.run)[0]
        native.claim()
    native.conn.close()
    view = native.query()["context"]
    assert view["phase"] == "unknown"
    assert view["artifact"] is None
    assert view["diagnostics"] == ["history_limit"]
