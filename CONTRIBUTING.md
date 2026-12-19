# Contributing

Use focused feature branches and pull requests. GPL-3.0-or-later. Keep credentials,
real boards/sessions, host-specific policies, logs and runtime state out of Git.
Do not patch Hermes core or replace native lifecycle/approval behavior.

## Verification

Requirements: Docker, Git, Bash, Python 3 for the Docker-boundary regression, and
an owned scratch directory. Product tests execute only in disposable non-root,
network-denied containers. Online image bootstrap uses unmodified official Hermes
tags and the release's frozen PM environment builder with its default pinned
interpreter, preserving lock overrides;
plugin test dependencies are pinned in `requirements-test.txt`. For v0.23.6 and
v1.0.7, the build packages only the plugin files in a disposable Git source. It
runs native `plugins install --ref … --enable` as uid 65532 from an empty home,
then verifies the checked-out pin and runs a fresh enabled listing. The other
targets retain native enablement from a staged directory. Offline tests use the installed
plugin and selection produced by that build, checking plugin bytes against the
mounted candidate; changed plugin code requires a rebuild. No live Hermes home,
credentials, board state or Docker socket is mounted.

```sh
export TMPDIR="$HOME/.cache/kanban-delivery-tests"
mkdir -p "$TMPDIR"
# Select v0.22.2, v0.22.5, v0.23.1, v0.23.3, v0.23.6 or v1.0.7.
export DELIVERY_EXPECTED_HERMES=v0.23.6
export DELIVERY_TEST_IMAGE="hermes-kanban-delivery:$DELIVERY_EXPECTED_HERMES"
docker build --build-arg HERMES_REF="$DELIVERY_EXPECTED_HERMES" -t "$DELIVERY_TEST_IMAGE" -f docker/Dockerfile .
bash scripts/verify-docker.sh
python3 scripts/test-docker-inputs.py
```

`DELIVERY_EXPECTED_HERMES` is required for canonical verification: a literal stock
release tag `vX.Y.Z`, without spaces, prerelease or build suffixes. It comes from
the caller or CI matrix, never the image's name or baked environment. The wrapper
forwards it explicitly; the offline verifier reads native runtime identity under
the test user and requires an exact match before syntax, lint, validate, Doctor
or pytest. Missing/malformed targets and unavailable or different runtime versions
fail closed. An image override does not change the requested target.

The canonical wrapper selects regular, nonlinked runtime/test inputs through Git
and ignore rules, mounts that snapshot read-only and removes its owned staging
and container on success/failure. Label-scoped container/volume/network queries
must succeed and show absence; cleanup failure remains nonzero. Reusable images
may remain. There is no global prune or automatic live installation.

Inside the container, `scripts/verify.sh` checks Bash syntax separately per script,
enforces Ruff C901 <=10 over every production Python module, runs native plugin
validate and Doctor, then discovers the real pytest suite. Exit failures propagate;
no tests discovered is an error. Native fixtures produce lifecycle states through
stock APIs, exercise registered tools and actual CLI adapters, and contrast
privacy/fences/incomplete or invalid review evidence with valid positives.

The v0.23.6 and v1.0.7 first-use test checks the enabled Git pin and calls both
public commands in fresh processes against a native task. It verifies the
selected policy, task identity and phase, observation-only status and unchanged
records. Every target judges the real manifest with its own `requires_hermes`
gate: all six targets are admitted, untested 1.0.x and later releases are not.

Policy sync tests use installed CLI entrypoints and native board producers in
disposable homes. They compare the published policy with the original decisions
and extensions, audit the registered handler separately from native startup,
and contrast contention, stale inputs and failed publication with a real apply.

The application-effects check observes attempted process/network/filesystem/SQLite
effects at the Python audit boundary; SQLite-managed reader WAL/SHM bookkeeping
is permitted. Intact-store first-call and partial-sidecar fixtures compare complete
committed logical history/schema and exact non-database settings, with real foreign
history. Separate damaged-header/frame contrasts retain independently known
WAL-only task/run/event history through both public handlers: recovered
`task_missing` and passing integrity checks document the README's completeness
limitation, not corruption detection or repair.
Native WAL preconditions and the actual non-root Python/SQLite runtime are checked
without forcing WAL around native safety. Lock regressions contrast tracked and
entirely plain same-process holders in WAL/DELETE modes with independent valid
writers; raw byte observers run in separate processes. `test-docker-inputs.py` exercises the actual wrapper with
an ignored supported-format canary inside `tests`, verifies forced-failure cleanup,
and proves that removing ignore filtering makes the regression fail. It also runs
the actual canonical verifier against a different valid release target, plus
missing/malformed targets, and requires refusal before product checks with owned
cleanup preserved. The matching-target canonical run supplies the positive case.

## CI and design

The `verify` workflow runs all six stock release targets on PRs and on pushes to
main, without duplicate feature-branch push suites. The plugin is one shared
component: all current product tests are affected by its runtime or verification
changes, so full PR testing is the conservative impact selection. Hosted results
are separate from local verification; do not claim a pass before the jobs run.

Keep one application path behind native adapters. Admission/storage, policy and
phase/artifact projections are separate responsibilities, not a second state
machine. Extend the bounded existing-store adapter only when public native reads
cannot preserve the application-read-only/bookkeeping and disclosure contract. Unknown evidence must
remain unknown. A recorded exact-source review is never effect authority.
