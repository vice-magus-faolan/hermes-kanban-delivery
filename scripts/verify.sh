#!/usr/bin/env bash
set -euo pipefail
expected=${DELIVERY_EXPECTED_HERMES-}
if [[ ! $expected =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; then
    printf 'Set DELIVERY_EXPECTED_HERMES to the requested stock release (vX.Y.Z).\n' >&2
    exit 2
fi
mkdir -p "$HOME"
export HERMES_HOME="$HOME/.hermes"
export HERMES_KANBAN_HOME="$HERMES_HOME"
mkdir -p "$HERMES_HOME"
# Native identity under the actual test user, independent of the image name.
if ! version=$(python -c 'from hermes_cli.version_info import get_version_info; print(get_version_info().derived_version)'); then
    printf 'Native runtime version unavailable under the test user.\n' >&2
    exit 1
fi
printf 'Native Hermes runtime: v%s; requested: %s\n' "$version" "$expected"
if [[ ! $version =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; then
    printf 'Native runtime version unavailable under the test user.\n' >&2
    exit 1
fi
if [[ v$version != "$expected" ]]; then
    printf 'Native runtime mismatch: expected %s, got v%s.\n' "$expected" "$version" >&2
    exit 1
fi
printf 'Runtime identity verified; starting product checks.\n'
bash -n scripts/verify-docker.sh
bash -n scripts/verify.sh
ruff check --no-cache --isolated --select C901 --config 'lint.mccabe.max-complexity = 10' __init__.py delivery
python -m hermes_cli.main plugins validate /source
python -m hermes_cli.main plugins doctor /source --ci
# Keep local feedback small. Every CI job runs full, which discovers every
# test without a filter.
smoke='selected_mount or native_safe or manifest_admits or pinned_install or native_phase or'
smoke+=' pending_and_returned or reopen or later_round_event or ambiguity or local_target_integration or invalid_integration or'
smoke+=' bad_siblings or worker_pin_defaults or registered_query_has_no_effect_attempts or'
smoke+=' policy_validate_reads_once or policy_sync_attempts or policy_invariants'
printf 'Verification suite: %s\n' "${1:-full}"
case ${1:-full} in
    quick) set -- -k "$smoke" ;;
    full) set -- ;;
    *) printf 'Expected quick or full.\n' >&2; exit 2 ;;
esac
python -m pytest -p no:cacheprovider -q tests "$@"
