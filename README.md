# Hermes Kanban Delivery

Delivery observations and operator policy commands for native Hermes Kanban.
GPL-3.0-or-later.

## Storage support: read before installing

Queries support intact native WAL and DELETE stores, including a first read after
normal native connections close and remove WAL sidecars. They read committed
state from SQLite, including commits still present only in an intact WAL. No
artificial open connection or journal-mode change is needed.

WAL support assumes an intact database and committed WAL records. SQLite can
silently ignore a damaged WAL header or checksum-invalid frame and subsequent
history, exposing an older internally consistent snapshot. Queries describe that
recovered snapshot: `task_missing` does not establish authoritative absence after
suspected corruption. Successful queries, `quick_check` and `integrity_check` do
not certify complete committed history or detect this loss. Do not use a suspected
damaged store to establish absence or complete delivery/review history; refer it
to the store owner without manipulating live sidecars.

Read-only means application records, schema, persistent settings and automation
remain unchanged, not that every database-directory byte is immutable. SQLite
owns ordinary reader bookkeeping: it may create/reconstruct `-wal` and `-shm`,
update the shared WAL index and leave sidecars after the reader closes. A closed
WAL store can acquire an empty WAL and a SHM file on its first read. The plugin
does not edit sidecars itself, checkpoint, initialize/migrate stores, change
journal mode or repair application data. If even SQLite-managed bookkeeping is
unacceptable, do not invoke these queries.

Run queries as the database owner's OS uid, or as root on supported deployments;
prefer the owner's uid. This is not advice to grant root or broaden permissions.
A different uid with directory write access can create sidecars owned by that uid
with `0644` permissions that prevent the database owner from writing.
The database must be readable. Missing WAL/SHM files generally require directory
write permission; shared-memory access may also require writable SHM. Existing
sidecars can permit read-only access under SQLite's own rules, but that is not
guaranteed for every filesystem or recovery state. Filesystems must support
SQLite's locking/shared-memory requirements; WAL is not a network-filesystem
coordination protocol.

`store_missing` means a regular existing store could not be discovered, including
when directory-search permissions make the path inaccessible; it does not prove
that no database or task exists. The plugin creates nothing in that case.
`store_schema_unsupported` means a table or column required by this query is
missing from the readable SQLite snapshot. Unrelated extra tables and columns
are allowed; this is not a release-version or database-integrity check. Ask the
store owner to confirm the Hermes version and use a plugin version verified for
that store's schema. Do not rename columns or edit live board files to make the
query pass: the plugin never initializes, migrates or repairs the database.
`native_store_unavailable` covers errors SQLite reports for unreadable/corrupt stores,
unavailable bookkeeping/recovery or lock contention. It does not mean a task is
missing or its policy invalid. There are no header/sidecar-evidence error guesses.
SQLite can rebuild missing SHM from valid committed WAL, but SHM cannot restore
missing WAL commits. Concurrent sidecar removal, hostile path manipulation,
journal changes and arbitrary recovery schedules are not guaranteed safe or
available. Leave unavailable results unresolved; do not manipulate live board
files or force a journal change to make an observation succeed.

## Install and query

This is a native directory plugin with no third-party Python runtime dependencies.
The test targets are stock Hermes v0.22.2, v0.22.5, v0.23.1, v0.23.3, v0.23.6,
v1.0.7 and v1.0.8 on Linux x86-64. The pinned first-use check below is for v0.23.6,
v1.0.7 and v1.0.8; the older targets test admission and queries from the installed
directory. Other releases and architectures are not verified. The manifest's
`requires_hermes` admits every release from v0.22.2 up to v1.0.8 except v1.0.0
through v1.0.6. The native gate can't express a union of ranges, so untested 0.x
releases, including any future v0.24 or later 0.x release, are admitted too.

### First use on stock Hermes v0.23.6, v1.0.7 or v1.0.8

Run as the board database owner, without `sudo`. Use the same Hermes profile for
installation and queries. The CLI requires normal in-process plugin loading (the
stock default); Hermes plugin-host isolation does not expose plugin CLI commands.
Do not relax a profile's isolation to make the commands appear.

For a new installation, choose a trusted full commit SHA. This example pins an
older delivered revision for the two selected-board queries on v0.23.6. Its
manifest excludes 1.x, so on v1.0.7 or v1.0.8 choose a trusted revision whose
`plugin.yaml` admits that release. For whole-policy validation or synchronization,
choose a trusted revision that includes the respective command. Review the
source before enabling it:

```sh
hermes plugins install vice-magus-faolan/hermes-kanban-delivery \
  --ref 7b286cbdba156b68cb6fd002ceaa3b9b38a003c7 --enable
hermes plugins list --enabled --plain
```

Check that the fresh listing shows `kanban-delivery` enabled at the expected
`git pinned@` revision. Installation alone, even with a zero exit status, does
not prove activation. On stock v0.23.6 the separate `--no-enable` install
succeeded in isolated checks, but the later `plugins enable` refused with
`SelectionRaced` (configuration digest mismatch). This is not a fix for that
two-command path, which was not exercised on v1.0.7 or v1.0.8. If admission refuses,
stop; don't force installation or edit the plugin selection by hand. On
v1.0.7 and v1.0.8 the combined command can pause at `Waiting for the default plugin
install to finish…` (about 100 seconds in isolated checks) before it reports
the plugin enabled. CI uses the same one-command installer with a
local Git source containing the candidate's packaged bytes, then runs fresh
queries with networking disabled.

### Select a board and task

Use an existing native board and a literal task ID from that board. Put the v2
policy in `kanban/delivery-policy.json` under the **shared Hermes root**
(`~/.hermes` by default), not under a named profile. If a policy already exists,
use its board entry or ask its owner to add one; do not replace the file. For a
disposable board named `project`, a minimal PR-only Git policy looks like this:

```json
{
  "policy_version": 2,
  "boards": {
    "project": {
      "mode": "git",
      "transport": "local",
      "repository": "/absolute/path/to/project",
      "integration_target_ref": "refs/heads/main",
      "local_target_integration": false,
      "review": {"required": true, "allowed_profiles": ["reviewer"]}
    }
  }
}
```

Substitute the real source path, target ref and authorized reviewer profile for
your board. Outside a worker, pass the exact board slug explicitly. In the second
command, replace `t_example` with the exact ID of a task that has native lifecycle
history, for example one currently claimed by a builder:

```sh
hermes delivery policy-check --board project
hermes delivery context --board project --task-id t_example
```

Expect `ok: true`, `policy.state: valid` and the selected policy in both replies.
Context also reports the task ID and the evidenced phase (`builder` in the claimed
example). Both say `authority: observation_only` and
`effect_clearance: not_established`. The queries do not change delivery records.

Enable the `kanban_delivery` toolset in the selected profile to expose model tools
`delivery_policy_check` and `delivery_context`. They accept only `board` and,
for context, `task_id`; they use exactly the same query handlers as the CLI.
The application-read-only boundary and SQLite bookkeeping exception apply to
these query handlers, not the complete Hermes CLI process: native CLI startup can write
logs and bootstrap files in the selected Hermes home before invoking a handler.
Outside a verified active worker, board selection is mandatory, even if a current
board is configured. A verified worker may omit its own board/task; cross-board
or cross-task requests, incomplete pins and stale/foreign actor pins are refused.
Identifiers are literal, never trimmed, normalized or repaired.

### Validate the shared policy before using it

From the active, unrestricted operator profile, run:

```sh
hermes delivery policy-validate
```

This checks the actual `kanban/delivery-policy.json` under the canonical shared
Hermes root. No board database is needed, even for Git boards. There are no
board, policy-file or profile overrides. The command refuses explicit Hermes
`--profile` selection and worker contexts (including incomplete pins). It also
refuses any `allowed_boards` setting for the loaded plugin in profile or managed
config, including empty, null or malformed values. Hermes uses the installed
plugin's registry key for that lookup, including category keys. An unknown plugin
identity, unreadable configuration or non-file config backend cannot establish
unrestricted access. The command never treats a permitted subset as a whole-file
pass.

The check requires an explicit integer `policy_version: 2`, a `boards` object
and literal board slugs. It checks every entry with the same board rules as the
selected queries: `git` with local or SSH transport, a literal absolute
repository path, a full target ref, explicit board-local `review`, and boolean
`local_target_integration` if present (`false` supports PR-only delivery).
SSH ports must be integers, not numeric strings. `none` and `unconfigured` are
valid entries but do not make a board ready to deliver. Optional defaults,
operational metadata and free-form restrictions are accepted as extension data,
not interpreted or emitted. Unlike a policy initializer, this command does not
fill in missing fields or coerce values. A repeated JSON key anywhere in the
document is refused, including an escaped spelling of the same key (such as
`"\u0070roject"` beside `"project"`). The selected-board queries apply that
rule only to what governs their answer (see
[Results and boundaries](#results-and-boundaries)).

For a check, exit `0` means the complete document passed; exit `1` means it was
missing, invalid, refused or unavailable. The CLI handles invalid command-line
syntax separately (exit `2`). A check emits one JSON reply. A valid document has
`ok: true`, `state: "valid"`, a `boards_checked` count and no diagnostics. An
invalid document returns safe codes and locations, for example:

```json
{
  "authority": "observation_only",
  "boards_checked": 4,
  "diagnostics": [
    {"board": "remote-build", "code": "ssh_invalid", "location": "boards[2]"},
    {"code": "board_key_invalid", "location": "boards[4]"}
  ],
  "effect_clearance": "not_established",
  "ok": false,
  "omitted_diagnostics": 0,
  "schema_version": 1,
  "state": "invalid"
}
```

`boards[2]` means the second entry in file order. A valid slug can identify its
entry; an invalid key is never echoed. The first failure per invalid entry is
reported, up to 128 entries; more failures increase `omitted_diagnostics` and
the check still fails. A file or envelope failure (such as `policy_duplicate_key`)
or an access refusal leaves `boards_checked` as `null`. The check uses the same
1 MiB regular-file limit and 32 KiB reply bound as the queries. It does not write
the policy, open a board database, run Git/SSH or commands, or use the network.
Native CLI startup may still write its own logs or bootstrap files. No result
grants delivery, reviewer or effect authority. If a sibling is broken, use
`policy-check` or `context` for an otherwise valid individual board.

### Preview and add missing board policies

From the active, unrestricted operator profile, run a read-only preview:

```sh
hermes delivery policy-sync
```

This uses the same access checks as `policy-validate`. The command refuses
workers (including Kanban session source without task pins), restricted plugin
instances, mismatched roots and explicit `-p`/`--profile` on the command line.
An unrestricted profile selected before launch is not a command-line override.
There are no board, policy-file or store selectors.

The command reads the existing UTF-8 v2 policy and the native `board.json`
identity markers. `default` exists even without a marker and is a non-moving
inbox for triage and coordination. Other boards with no default workspace get
`none`; those with a workspace get `unconfigured` until explicitly registered.
The handler never probes a workspace path. Archived boards and directories
without a marker (including DB-only stubs) are not added. Existing entries are
never refreshed or pruned. A marker, when present, must match the literal
directory slug and include native archive and workspace fields; malformed,
unreadable, linked or ambiguous inputs stop sync rather than falling back to
default metadata. The scan is bounded to 512 immediate inventory entries and
64 KiB per marker. The input and full candidate each have a 1 MiB limit.

When the preview is acceptable, and only with exclusive operator access to the
policy and board inventory, run:

```sh
hermes delivery policy-sync --apply
hermes delivery policy-validate
```

Use the exact `--apply` spelling; the command does not accept abbreviations.
Apply recomputes the plan from current inputs, not from a saved preview. Exit
`0` returns `preview`, `applied` or `unchanged`. Counts distinguish scanned
boards, archived boards, already registered active boards and missing entries.
The reply shows up to 128 proposals in slug order and reports how many it
omitted. Apply adds *all* reported missing entries, not just the visible sample.
The JSON reply is at most 32 KiB and contains no policy values beyond proposed
modes, no paths and no raw errors. Exit `1` reports `failed` or `refused` with a
safe code. Invalid CLI syntax exits `2`. An unchanged apply does not rewrite
the policy.

Run apply as the policy owner on a trusted local filesystem. Exclude the
incumbent dispatch and maintenance writers, manual editors and concurrent
board changes before running it; this command does not stop or replace them.
Cooperating applies lock the existing `kanban` directory without a lock file;
a second apply while the lock is held fails with `policy_sync_busy`. The
handler checks the inventory and the policy identity and bytes again just
before replacement. `policy_stale` means a new preview is needed. Neither the
lock nor the checks exclude independent writers that ignore the lock.

Apply inserts only new entries into `kanban/delivery-policy.json` under the
canonical shared Hermes root. It validates the full candidate before staging,
preserves existing policy bytes and the file's owner, group and permission bits,
and refuses unsupported protections (e.g. hard links, extended attributes or
ACLs). It writes a private temporary sibling and publishes via one atomic
replace. A pre-replacement failure leaves the incumbent policy in place and
removes the temporary in normal error handling. If an interruption or cleanup
failure leaves a `.delivery-policy-sync-*.tmp` file, do not install it: confirm
no apply is active, have the owner inspect and remove that file, and preview
again. An `applied` reply with `policy_directory_sync_failed` means replacement
occurred but crash durability could not be confirmed; check the persisted
policy rather than assuming rollback. Keep an owner-controlled backup before
applying if recovery is needed. Restore only under exclusive access and after
checking for intervening decisions.

Preview and refusal do not write application files. Neither command reads
board databases, runs subprocesses, uses the network, mutates boards or tasks,
registers repositories, or grants delivery or effect authority. The two model
tools and whole-policy validation remain read-only; native CLI startup still
owns its separate log and bootstrap behavior.

## Results and boundaries

The two selected-board query replies distinguish request success (`ok`) from
policy validity and evidence completeness. Their policy states are `valid`,
`missing`, `unconfigured`, `invalid` and `not_applicable`. Only the selected
board's v2 policy is validated by those queries. Applicable
Git invariants include explicit local/SSH source, full target ref, board-local
reviewer authorization and boolean local-target integration. An SSH host or user
starting with `-` is rejected as `ssh_invalid`; hyphens inside either field are
allowed. Missing optional integration/effect settings remain unknown; PR-only
`false` is preserved. Commands and free-form policy prose are not returned. No
defaults or board registrations are saved.

A selected answer is refused as `invalid` with `policy_duplicate_key` when a
JSON key repeats where it could change that answer: `policy_version`, `boards`
or `defaults` at the top level; the selected board's slug in `boards`; or any
key anywhere inside the selected board's entry or `defaults`. Escaped
spellings count as the same key, so `"local_target_\u0069ntegration"` repeats
`"local_target_integration"`. The reply names no other board or value, and the
context query still reports accessible native task information. A repeated key
confined to another board's entry, another board's slug or uninterpreted
top-level extension data does not change the selected answer. Use
`policy-validate` to find it; whole-document validation still refuses it.

`local_target_integration` concerns only the board's `integration_target_ref`
(normally the default branch). The selected Git config reports it as:

| Value | Meaning |
| --- | --- |
| `false` | PR-only delivery: work reaches the target ref only through a pull request merge, not a local update. |
| `true` | The policy records local target integration as a supported route for this board. |
| `null` | Omitted from the policy: unknown. It is not `true` and supports no local update. |

An explicit JSON `null` or a non-boolean value is `local_target_integration_invalid`.
`policy.config.effects.push` is a separate, categorical restriction on push
effects. It does not distinguish a topic-branch push from an update of the
target ref, and anything other than a known category is `unknown`. Neither
field nor any combination of them grants push, merge or target integration:
every reply still says `effect_clearance: not_established`.

Both queries report an unreadable file as `policy_unreadable` and JSON nested too
deeply to parse as `policy_nesting_limit`. In either case the policy is `invalid`,
but the context query still reports accessible native task information. Check the
file's read permissions or reduce the JSON nesting, respectively. Native store
failures and access fences remain separate query errors.

Context reports the native phase, actor/run, declared source, next assigned owner
and available exact artifact identity:

| `phase` | Native evidence | `next_owner` |
| --- | --- | --- |
| `builder` | Claimed for a first pass, or for work with no pending or returned handoff. | the builder |
| `awaiting_reviewer` | A handoff is pending and unclaimed. | the assigned reviewer |
| `reviewer` | Claimed from the review column. | the reviewer |
| `returned_builder` | The reviewer's own run ended in `changes_requested`. | the builder named by that event |
| `reopened_builder` | A pending review was withdrawn with the native reopen (`review_reopened`). This is not a reviewer verdict. | the builder who made that handoff |
| `completed` | The latest run completed the task. | none |
| `unknown` | Evidence is missing, conflicting or over a limit; see `diagnostics`. | none |

`returned_builder` and `reopened_builder` apply while the work is queued (`actor`
and `run_id` are `null`) and after the builder claims it. A reopened round lasts
through crashed or reclaimed runs until a fresh handoff. A reviewer's return is
recognized only directly after the reviewer's run: a retry after the returned
builder's run ends is `unknown` while queued and `builder` once claimed.

For `reopened_builder`, the reopen must directly follow the handoff it withdrew,
and the handoff, the reopen and the current assignee or claimant must name the
same builder. Otherwise the phase is `unknown`, usually with
`reopen_provenance_missing`; that includes a task reassigned after the reopen and
a builder claim on a handoff that nothing withdrew. The next owner is an
observation, not permission to act.

A handoff is current only until the next native handoff, changes request, reopen
or completion. After a reopen, the earlier artifact and any verdict on it are
withheld (`artifact_not_current` or `handoff_stale`), while the native records
stay as they were. The next round needs its own handoff and verdict. A native
review request made without a run, summary or metadata records no artifact, so it
never brings the earlier one back.

Git commits must be full lowercase SHA-1 identifiers.
Report handoffs must explicitly declare `artifact_kind: report` with a nonempty
`artifacts` list of `{path, sha256}`; completed review uses `reviewed_artifacts`.
Report paths are identities only: files are never fetched or hashed by queries.
Mixed identities and missing provenance remain unknown/partial, not Git fallbacks.

A `review.state` of `recorded` requires native review-claim/handoff/completion
provenance, explicit affirmative metadata, matching exact identity and an
independent board-authorized reviewer. It is a recorded fact, not clearance to
publish, merge, deploy or continue after a stop. Every successful response says
`authority: observation_only` and `effect_clearance: not_established`. Recorded
categorical effect restrictions are in `policy.config.effects`; unstructured
restrictions and follow-up instructions in prose are intentionally not interpreted.

### Recording a reviewable Git or report handoff

Use the native Kanban tools; no separate recorder is involved. The builder hands
off with `kanban_request_review` naming an independent reviewer profile that the
board policy lists in `review.allowed_profiles`. The reviewer, claimed natively
from the review column, records the verdict with `kanban_complete`. Both sides
declare the same artifact type. For Git, use the full lowercase 40-character SHA:

```json
{"commit": "<full commit SHA>"}
{"approved": true, "review_outcome": "approved", "reviewed_commit": "<same full SHA>"}
```

The first line is the builder's handoff `metadata`, the second the reviewer's
completion `metadata`. For a report, declare `artifact_kind: report` on **both**
sides and repeat the exact identities (at most 16; absolute paths; SHA-256 in
lowercase hex):

```json
{"artifact_kind": "report", "artifacts": [{"path": "/reports/review.md", "sha256": "<64 hex>"}]}
{"artifact_kind": "report", "approved": true, "review_outcome": "approved",
 "reviewed_artifacts": [{"path": "/reports/review.md", "sha256": "<same 64 hex>"}]}
```

Queries compare report identities literally; they never open, fetch or hash the
files. With these handoffs, `hermes delivery context --board <slug> --task-id <id>`
and the `delivery_context` tool give the same reply, for example:

```json
"review": {
  "state": "recorded", "run_id": 42, "reviewer": "reviewer",
  "artifact": {"kind": "report", "artifacts": [{"path": "/reports/review.md", "sha256": "…"}]},
  "effect_clearance": "not_established",
  "session": {"state": "matched"}
}
```

`recorded` applies only to a handoff that is still current. Each of these is not a
recorded review: `approved` other than JSON `true` or a missing `review_outcome:
"approved"` (`unknown`, `explicit_review_missing`); a reviewed commit or report
digest differing from the handoff (`review_artifact_mismatch`); a builder
reviewing its own handoff (`review_not_independent`); a reviewer outside the
board's list (`reviewer_unauthorized`); nonempty `blocking_findings`
(`review_contradictory`); Git and report fields mixed in the verdict
(`artifact_identity_mixed`) or the handoff (the context reports that code and
the review `review_handoff_missing`); and an approval naming an earlier artifact
after a newer handoff. Those replies have `state: invalid` or `unknown` and no
`session`.

### Review session evidence

`review.session` appears only with `review.state: recorded`. It reports whether
the verdict run's native `worker_session_id` (stamped by stock workers in
completion metadata) equals the session in that run's `owner_admitted` event.
Only an admission for the same task and the same run counts; an admission for
the handoff run, another task or no run never binds. Identifiers are compared
literally and are never returned.

| `session.state` | Meaning | Diagnostics |
| --- | --- | --- |
| `matched` | A nonblank worker session and exactly one admission for the run agree. | none |
| `missing` | Evidence was not recorded: no worker session stamp, or no admission (for example a Hermes release or path without owner admission). | `worker_session_missing`, `admission_missing` |
| `mismatched` | Both exist and disagree. | `session_mismatch` |
| `ambiguous` | More than one admission for the verdict run. | `admission_duplicate` |
| `malformed` | A blank, non-string, control-character or over-512-character session, or an unreadable admission. | `worker_session_malformed`, `admission_malformed` |

An admission is unreadable when its payload is not a JSON object, is longer than
65,536 characters, has no valid `session_id`, or nests arrays and objects more
than 32 levels deep (the payload object itself is level 1). Depth is counted on
the raw text before decoding, ignoring brackets inside strings, so the result
does not depend on the Python version, recursion limit or stack size.

If several apply, the state follows that order of precedence: `malformed`, then
`ambiguous`, then `missing`; all applicable diagnostics are listed. For example,
a damaged admission beside a second one, in either order, is `malformed` with
`admission_malformed` and `admission_duplicate`; two readable admissions are
`ambiguous`. `missing` does not withdraw the recorded review: older stores remain
usable, but binding is unproven. `matched` adds no authority and does not
establish who acted outside native records; `effect_clearance` remains
`not_established`. A stored match does not prove who supplied the value: on
the tested releases, the stock worker tool stamps its own session only for its
own task, and other native completion paths store a caller-supplied
`worker_session_id` as given. Read cost is one task- and run-scoped query of at
most two admission rows, in event order, in the same snapshot; later admissions
are not read.

Session evidence is optional and never displaces the verdict. If adding
`session` would push a reply over the 32,768-byte response cap, `session` is
omitted and the recorded review is returned unchanged, with complete artifact
identities. A `recorded` review without `session` therefore means the evidence
did not fit. A reply that exceeds the cap even without `session` is still
`response_limit`.

Reads use the native shared board root, not another profile's private stores.
For an additional profile-local narrowing, configure plugin setting
`allowed_boards` as a list of literal slugs; absent means the ordinary shared
native board scope, and an empty list denies every board. Runtime arguments cannot
select files, databases, profiles or policy paths. Canonical stores outside the
resolved shared root, redirected symlinks and mismatched environment pins fail
closed. Native Kanban remains the only lifecycle authority: its own tools record
handoffs, changes requests, reopens and verdicts, and this plugin only reads them.
Outcome Loop retains its own responsibilities.

No task bodies, titles, comments, transcripts, arbitrary metadata or command
strings are exposed. No repository/Git/SSH/subprocess/network operations occur
inside queries. The plugin never initializes/migrates stores, records approvals,
changes configuration/current board or installs enforcement hooks.

## Limits and compatibility adapter

Policy input must be a regular file and is capped at 1 MiB; FIFOs and other
nonregular inputs are refused without waiting for a writer. Each task query reads
at most 128 runs and 512 relevant lifecycle events, with 65,536 characters per
metadata/payload TEXT field (SQLite `length`, not UTF-8 bytes) and a bounded
SQLite work budget. Larger/incomplete history is explicitly unknown, never a
truncated history presented as complete. Encoded replies are capped at 32 KiB;
`response_limit` refuses an oversized result instead of silently truncating an
identity. Paths are limited to 1024 characters; reviewer lists to 32 entries;
report lists to 16 identities. Diagnostics are code-authored, never raw exceptions.

Stock native `connect` can initialize/migrate, and `kanban_show` includes prose,
unrelated role history and a capped event tail. `delivery/store.py` is therefore
a narrow read-only SQLite compatibility adapter for the seven tested release
schemas (v0.22.2, v0.22.5, v0.23.1, v0.23.3, v0.23.6, v1.0.7 and v1.0.8). It uses
task-local parameterized SELECTs in one snapshot, `mode=ro` and `query_only`,
without schema repair or lifecycle SQL writes. Native profile/root
and dispatcher-ownership helpers retain their existing scope semantics. Required
columns are checked in the same bounded snapshot as their reads; pinned policy
checks require only worker-identity columns, while unpinned policy checks do not
open a database. Schema changes require re-verification. Query connections use
native lifecycle tracking and close only their own handle. No raw database,
header or sidecar descriptor is opened, avoiding process-wide raw-close lock
loss for both tracked and plain same-process SQLite holders. Tracking protects
the query's own lifetime from
cooperating native probes; it cannot control unrelated raw I/O by other code.
Each snapshot has a one-second SQLite lock wait and a bounded progress budget;
there are no retries. A pinned worker's policy validation and final context use
separate snapshots and revalidate identity, not one atomic policy/context view.
Normal reader locking and the documented WAL/SHM bookkeeping are not application
state mutation. The filesystem/concurrency limitations above still apply.
Unavailable stores are not created. Operator control of native
homes/pins is trusted; this is not an OS sandbox against arbitrary installed code.

See [CONTRIBUTING.md](CONTRIBUTING.md) for the canonical container/CI checks.
