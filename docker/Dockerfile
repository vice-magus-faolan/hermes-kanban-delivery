# Online dependency bootstrap; product execution is network-denied.
FROM python:3.14.0-slim-bookworm@sha256:9bbb8720ae0a24a6ca8dd678bfdf57818fe70caf54c52a53ec01d8db43405056
ARG HERMES_REF=v0.23.3
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates bash && rm -rf /var/lib/apt/lists/*
RUN case "$HERMES_REF" in v0.22.2|v0.22.5|v0.23.1|v0.23.3|v0.23.6|v1.0.7|v1.0.8) ;; *) exit 2 ;; esac && \
    git clone --depth 1 --branch "$HERMES_REF" https://github.com/NousResearch/hermes-agent.git /opt/hermes && \
    git config --system --add safe.directory /opt/hermes
COPY requirements-test.txt /opt/requirements-test.txt
ENV HOME=/opt/runtime-build-home HERMES_HOME=/opt/runtime-build-home/.hermes
RUN PYTHONPATH=/opt/hermes python -m pm.build_env --source /opt/hermes --cache /opt/pm-cache --export-requirements /opt/core-requirements.txt && \
    PYTHONPATH=/opt/hermes python -m pm.build_env --source /opt/hermes --out /opt/runtime --cache /opt/pm-cache --no-install-project && \
    python -m pip --python /opt/runtime install --no-cache-dir -c /opt/core-requirements.txt -r /opt/requirements-test.txt && \
    chmod -R a+rX /opt/hermes /opt/runtime /opt/runtime-build-home && \
    # chmod changes every ctime; refresh only Git's stat cache so the native
    # version probe's read-only `git status` does not rehash the tree (~6 s per
    # CLI process on v1.0.7). Tracked content and status output are unchanged.
    git -C /opt/hermes update-index -q --refresh && test -z "$(git -C /opt/hermes status --porcelain -uno)"
ENV PATH=/opt/runtime/bin:$PATH PYTHONPATH=/opt/hermes HOME=/scratch/home HERMES_HOME=/scratch/home/.hermes TMPDIR=/scratch PYTHONDONTWRITEBYTECODE=1 HERMES_AGENT_ROOT=/opt/hermes
COPY plugin.yaml __init__.py /opt/plugin-source/
COPY delivery/*.py /opt/plugin-source/delivery/
# Pinned first use runs on v0.23.6, v1.0.7 and v1.0.8; the older matrix targets
# keep the existing directory admission.
RUN mkdir -p /scratch /opt/fixture/user && \
    if [ "$HERMES_REF" = v0.23.6 ] || [ "$HERMES_REF" = v1.0.7 ] || [ "$HERMES_REF" = v1.0.8 ]; then \
        chown -R 65532:65532 /opt/fixture /opt/plugin-source; \
    else \
        mkdir -p /opt/fixture/home/plugins && \
        mv /opt/plugin-source /opt/fixture/home/plugins/kanban-delivery && \
        export HOME=/opt/fixture/user HERMES_HOME=/opt/fixture/home HERMES_RUNTIME_DIR=/opt/fixture/tools && \
        python -m hermes_cli.main plugins enable kanban-delivery && \
        python -m hermes_cli.main plugins list && chmod -R a+rX /opt/fixture; \
    fi
USER 65532:65532
# A local Git remote pins the candidate's packaged bytes without publishing the
# candidate or exposing the host checkout. Use the same native installer as HTTPS.
RUN set -eu; if [ "$HERMES_REF" = v0.23.6 ] || [ "$HERMES_REF" = v1.0.7 ] || [ "$HERMES_REF" = v1.0.8 ]; then \
        export HOME=/opt/fixture/user HERMES_HOME=/opt/fixture/home HERMES_RUNTIME_DIR=/opt/fixture/tools TMPDIR=/opt/fixture/user; \
        test ! -e "$HERMES_HOME"; \
        git -C /opt/plugin-source init -q --initial-branch=main; \
        git -C /opt/plugin-source add -- plugin.yaml __init__.py delivery; \
        git -C /opt/plugin-source -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm 'Package candidate plugin'; \
        revision=$(git -C /opt/plugin-source rev-parse HEAD); \
        printf 'Native first-use pin: %s (uid=%s)\n' "$revision" "$(id -u)"; \
        python -m hermes_cli.main plugins install file:///opt/plugin-source --ref "$revision" --enable; \
        test "$(git -C "$HERMES_HOME/plugins/kanban-delivery" rev-parse HEAD)" = "$revision"; \
        python -m hermes_cli.main plugins list --enabled --plain > /opt/fixture/enabled; \
        grep -E "^enabled +git pinned@$(printf '%.8s' "$revision") +[^ ]+ +kanban-delivery$" /opt/fixture/enabled; \
        printf '%s\n' "$revision" > /opt/fixture/revision; \
    fi
WORKDIR /source
CMD ["bash", "scripts/verify.sh"]
