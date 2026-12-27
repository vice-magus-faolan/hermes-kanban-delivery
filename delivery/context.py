# SPDX-License-Identifier: GPL-3.0-or-later
"""Project native lifecycle evidence, without granting workflow authority."""
from __future__ import annotations

from .values import SHA, SHA256, QueryError, literal, path, profile, text


def artifact(metadata: dict, reviewed: bool = False) -> dict:
    kind = metadata.get("artifact_kind", "git")
    if kind == "report":
        if any(k in metadata for k in ("commit", "reviewed_commit")):
            raise QueryError("artifact_identity_mixed")
        entries = metadata.get("reviewed_artifacts" if reviewed else "artifacts")
        return {"kind": "report", "artifacts": report_entries(entries)}
    if kind != "git" or any(k in metadata for k in ("artifacts", "reviewed_artifacts")):
        raise QueryError("artifact_identity_mixed")
    commit = metadata.get("reviewed_commit" if reviewed else "commit")
    if not literal(commit, SHA):
        raise QueryError("artifact_identity_missing")
    if reviewed and "commit" in metadata and metadata["commit"] != commit:
        raise QueryError("artifact_identity_contradictory")
    return {"kind": "git", "commit": commit}


def report_entries(entries: object) -> list[dict]:
    if not isinstance(entries, list) or not 1 <= len(entries) <= 16:
        raise QueryError("report_identity_invalid")
    seen, result = set(), []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"path", "sha256"}:
            raise QueryError("report_identity_invalid")
        location = path(entry["path"])
        if not location or location in seen or not literal(entry["sha256"], SHA256):
            raise QueryError("report_identity_invalid")
        seen.add(location)
        result.append({"path": location, "sha256": entry["sha256"]})
    return result


def event_for(events: list[dict], run: dict, kind: str) -> dict | None:
    matching = [e for e in events if e["run_id"] == run["id"] and e["kind"] == kind]
    if len(matching) != 1:
        return None
    return matching[0]


# Native events that open or close a review round; runs use the same words as outcomes.
# A claim or a retry only says who is working, not which round it belongs to.
ROUND_KINDS = ("review_requested", "changes_requested", "review_reopened", "completed")


def last_transition(events: list[dict], before: int | None = None) -> dict | None:
    """The latest round event, or the latest one preceding the claim of run ``before``.

    Native reopens belong to the task, not to a run, so only event order places
    them among handoffs and claims. Without such a claim, all history counts.
    """
    claims = [e["id"] for e in events if e["kind"] == "claimed" and e["run_id"] == before]
    return next((e for e in reversed(events)
                 if e["kind"] in ROUND_KINDS and (not claims or e["id"] < claims[0])), None)


def handoff_before(runs: list[dict], events: list[dict], before: int) -> dict:
    """The handoff still current for run ``before``; any later round event retires it."""
    handoff, requested = latest_handoff(runs, events, before)
    if last_transition(events, before) is not requested:
        raise QueryError("handoff_stale")
    return handoff


def latest_handoff(runs: list[dict], events: list[dict], before: int) -> tuple[dict, dict]:
    prior = [r for r in runs if r["id"] < before]
    handoffs = [r for r in prior if r["outcome"] == "review_requested"]
    if not handoffs:
        raise QueryError("handoff_missing")
    handoff = handoffs[-1]
    if handoff["status"] != "review" or handoff["ended_at"] is None:
        raise QueryError("handoff_incomplete")
    requested = event_for(events, handoff, "review_requested")
    if not requested or requested["payload"].get("implementer") != handoff["profile"] or not profile(handoff["profile"]):
        raise QueryError("handoff_provenance_missing")
    if any(r["id"] > handoff["id"] and r["outcome"] in ROUND_KINDS for r in prior):
        raise QueryError("handoff_stale")
    return handoff, requested


def reopened(runs: list[dict], events: list[dict], before: int, owner: object) -> bool:
    """Whether the current round began with a native reopen returning work to ``owner``.

    A reopen names an owner only when it directly follows the handoff it withdrew
    and that handoff, the reopen and the current owner agree on the implementer.
    """
    boundary = last_transition(events, before)
    if boundary is None or boundary["kind"] != "review_reopened":
        return False
    handoff, requested = latest_handoff(runs, events, before)
    withdrawn = last_transition([e for e in events if e["id"] < boundary["id"]])
    implementer = boundary["payload"].get("implementer")
    if withdrawn is not requested or not owner == handoff["profile"] == implementer:
        raise QueryError("reopen_provenance_missing")
    return True


def run_role(run: dict, events: list[dict]) -> str:
    claimed = event_for(events, run, "claimed")
    if not claimed or claimed["payload"].get("run_id") != run["id"]:
        raise QueryError("claim_provenance_missing")
    source = claimed["payload"].get("source_status")
    if source not in (None, "review"):
        raise QueryError("claim_provenance_invalid")
    return "reviewer" if source == "review" else "builder"


def phase(task: dict, runs: list[dict], events: list[dict]) -> tuple[str, dict | None]:
    active = [r for r in runs if r["ended_at"] is None]
    if task["status"] == "running":
        if len(active) != 1 or active[0]["id"] != task["current_run_id"]:
            raise QueryError("active_run_inconsistent")
        run = active[0]
        if run["status"] != "running" or run["outcome"] is not None or not profile(run["profile"]):
            raise QueryError("active_run_inconsistent")
        role = run_role(run, events)
        if last_transition(events) is not last_transition(events, run["id"]):
            raise QueryError("active_run_inconsistent")
        return (builder_role(run, runs, events) if role == "builder" else role), run
    if active:
        raise QueryError("active_run_inconsistent")
    return closed_phase(task, runs, events)


def builder_role(run: dict, runs: list[dict], events: list[dict]) -> str:
    """Why this builder has the work: a first pass, a reviewer's return or a native reopen."""
    if reopened(runs, events, run["id"], run["profile"]):
        return "reopened_builder"
    start = last_transition(events, run["id"])
    prior = [r for r in runs if r["id"] < run["id"]]
    if prior and prior[-1]["outcome"] == "changes_requested":
        changes = event_for(events, prior[-1], "changes_requested")
        if not changes or changes is not start or changes["payload"].get("implementer") != run["profile"]:
            raise QueryError("return_provenance_missing")
        return "returned_builder"
    # A builder claim on a still-pending handoff has lost the record of what withdrew it.
    outcomes = [r["outcome"] for r in prior if r["outcome"] in ROUND_KINDS]
    if (start and start["kind"] == "review_requested") or outcomes[-1:] == ["review_requested"]:
        raise QueryError("reopen_provenance_missing")
    return "builder"


def closed_phase(task: dict, runs: list[dict], events: list[dict]) -> tuple[str, dict | None]:
    latest = runs[-1] if runs else None
    if latest and task["status"] == "done" and latest["outcome"] == "completed":
        completed = event_for(events, latest, "completed")
        if latest["status"] != "done" or not completed or completed is not last_transition(events):
            raise QueryError("completion_provenance_missing")
        return "completed", latest
    if latest and task["status"] == "review" and latest["outcome"] == "review_requested":
        handoff_before(runs, events, latest["id"] + 1)
        return "awaiting_reviewer", latest
    if latest and task["status"] in {"ready", "todo"}:
        return queued_role(task, latest, runs, events), None
    raise QueryError("phase_evidence_incomplete")


def queued_role(task: dict, latest: dict, runs: list[dict], events: list[dict]) -> str:
    if reopened(runs, events, latest["id"] + 1, task["assignee"]):
        return "reopened_builder"
    if latest["outcome"] == "changes_requested":
        changes = event_for(events, latest, "changes_requested")
        if changes and changes is last_transition(events) and changes["payload"].get("implementer") == task["assignee"]:
            return "returned_builder"
    raise QueryError("phase_evidence_incomplete")


def candidate(role: str, run: dict | None, runs: list[dict], events: list[dict]) -> tuple[dict, dict]:
    if not run:
        raise QueryError("artifact_not_current")
    if role == "awaiting_reviewer":
        handoff = run
    elif role == "reviewer":
        handoff = handoff_before(runs, events, run["id"])
    elif role == "completed" and run_role(run, events) == "reviewer":
        handoff = handoff_before(runs, events, run["id"])
    elif role == "completed":
        return artifact(run["metadata"]), run
    else:
        raise QueryError("artifact_not_current")
    return artifact(handoff["metadata"]), handoff


def review_fact(run: dict | None, handoff: dict | None, identity: dict | None,
                events: list[dict], policy: dict) -> dict:
    if run is None or run["outcome"] != "completed":
        return {"state": "not_recorded"}
    metadata = run["metadata"]
    if metadata.get("approved") is not True or metadata.get("review_outcome") != "approved":
        return {"state": "unknown", "diagnostics": ["explicit_review_missing"]}
    try:
        validate_review(run, handoff, identity, events, policy)
    except QueryError as exc:
        return {"state": "invalid", "diagnostics": [str(exc)]}
    return {"state": "recorded", "run_id": run["id"], "reviewer": profile(run["profile"]),
            "artifact": identity, "effect_clearance": "not_established"}


def validate_review(run: dict, handoff: dict | None, identity: dict | None,
                    events: list[dict], policy: dict) -> None:
    if run_role(run, events) != "reviewer" or not event_for(events, run, "completed"):
        raise QueryError("review_provenance_missing")
    if not handoff or handoff["id"] >= run["id"] or identity is None:
        raise QueryError("review_handoff_missing")
    if run["profile"] == handoff["profile"]:
        raise QueryError("review_not_independent")
    allowed = policy.get("config", {}).get("review", {}).get("allowed_profiles", [])
    if policy.get("state") != "valid" or run["profile"] not in allowed:
        raise QueryError("reviewer_unauthorized")
    if run["metadata"].get("blocking_findings") not in (None, [], (), ""):
        raise QueryError("review_contradictory")
    if artifact(run["metadata"], reviewed=True) != identity:
        raise QueryError("review_artifact_mismatch")


SESSION_STATES = (("malformed", ("worker_session_malformed", "admission_malformed")),
                  ("ambiguous", ("admission_duplicate",)),
                  ("missing", ("worker_session_missing", "admission_missing")))


def session_id(value: object) -> str | None:
    """A literal, nonblank session identifier; compared exactly and never emitted."""
    identifier = text(value)
    return identifier if identifier and identifier.strip() else None


def admitted_session(admissions: list[dict | None]) -> tuple[str | None, list[str]]:
    """Judge every sampled admission: a damaged one is reported even beside a duplicate."""
    if not admissions:
        return None, ["admission_missing"]
    sessions = [session_id(item.get("session_id")) if item is not None else None for item in admissions]
    codes = []
    if None in sessions:
        codes.append("admission_malformed")
    if len(sessions) > 1:
        codes.append("admission_duplicate")
    return (None if codes else sessions[0]), codes


def session_fact(metadata: dict, admissions: list[dict | None]) -> dict:
    """Whether the verdict run's stamped worker session is the one admitted for that run.

    Separate from the recorded review: absence is ``missing`` (for example a release
    without owner admission), never a disagreement, and a match grants nothing.
    """
    claimed, worker = None, "worker_session_missing"
    if "worker_session_id" in metadata:
        claimed = session_id(metadata["worker_session_id"])
        worker = None if claimed else "worker_session_malformed"
    admitted, admission = admitted_session(admissions)
    diagnostics = [worker, *admission] if worker else admission
    if not diagnostics:
        if claimed == admitted:
            return {"state": "matched"}
        return {"state": "mismatched", "diagnostics": ["session_mismatch"]}
    state = next(name for name, codes in SESSION_STATES if any(code in codes for code in diagnostics))
    return {"state": state, "diagnostics": diagnostics}


def project(task: dict, runs: list[dict], events: list[dict], policy: dict) -> dict:
    result = {"phase": "unknown", "actor": None, "run_id": None, "artifact": None,
              "artifact_run_id": None, "review": {"state": "unknown"}, "next_owner": None,
              "source": {"workspace_kind": text(task["workspace_kind"], 32),
                         "workspace": path(task["workspace_path"]), "branch": text(task["branch_name"], 256),
                         "repository": path(policy.get("config", {}).get("repository"))}, "diagnostics": []}
    try:
        role, run = phase(task, runs, events)
    except QueryError as exc:
        result["diagnostics"].append(str(exc))
        return result
    result.update(phase=role, actor=profile(run["profile"]) if run else None,
                  run_id=run["id"] if run else None)
    result["next_owner"] = profile(task["assignee"]) if role != "completed" else None
    identity, handoff = None, None
    try:
        identity, handoff = candidate(role, run, runs, events)
        result.update(artifact=identity, artifact_run_id=handoff["id"])
    except QueryError as exc:
        result["diagnostics"].append(str(exc))
    result["review"] = review_fact(run, handoff, identity, events, policy)
    return result
