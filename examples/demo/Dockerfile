# syntax=docker/dockerfile:1
# appcore's Debian image for an app. Copy this to the app's Dockerfile and fill in the parts marked APP.
#
# What every app image gets:
#   - Debian 13 (trixie) with Python 3.12, pinned by digest: a rebuild can't pick up a different base
#   - the app runs as user `app` (uid 1000), never as root, so files it makes always belong to it
#   - SIGTERM handled by the app (appcore.jobs.install_signal_handlers), so `docker stop` lets it finish or
#     save its jobs; compose's `init: true` (Docker's bundled tini) reaps stray child processes
#   - folders for the data zones, owned by `app`: /data (inputs, write once), /state (app records),
#     /cache (downloaded models, safe to lose), /scratch (job working files), /backup (snapshots);
#     /images and /config are mounted read only
#   - a health check (python -m appcore.health, no curl needed)
#
# To move to a newer base: docker pull python:3.12-slim-trixie, then put the new digest from
# `docker inspect --format '{{index .RepoDigests 0}}' python:3.12-slim-trixie` below.
ARG PYTHON_IMAGE=python:3.12-slim-trixie@sha256:37fc60d303cb9294d3718b5b48998a0210bb1c73611c1399ef5eb7964c0536e5
FROM ${PYTHON_IMAGE}

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore HOME=/home/app XDG_CACHE_HOME=/cache/xdg MPLCONFIGDIR=/cache/matplotlib

RUN groupadd --gid 1000 app \
 && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin app \
 && install -d -o app -g app -m 0750 /data /state /cache /scratch /backup \
 && install -d -m 0755 /images /config /app

# APP: Python packages from a lock file with hashes, made with
#   uv pip compile --generate-hashes --python-version 3.12 requirements.in -o requirements.lock
# (PyTorch's CPU wheels: add --index-url https://download.pytorch.org/whl/cpu --extra-index-url https://pypi.org/simple)
COPY examples/demo/requirements.lock /app/requirements.lock
RUN if [ -s /app/requirements.lock ]; then pip install --require-hashes --no-deps -r /app/requirements.lock; fi

# APP: the code. appcore/ and web/core/ are the vendored shared core.
WORKDIR /app
COPY appcore /app/appcore
COPY web/core /app/web/core
COPY examples/demo/demo /app/demo
RUN python -m compileall -q /app

USER app
# APP: the port the app listens on inside the container (compose publishes it on 127.0.0.1 only),
# and its jobs folder (for `python -m appcore.jobs drain` in deploy.sh)
ENV PORT=8000 APPCORE_JOBS_DIR=/state/jobs
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 CMD ["python", "-m", "appcore.health"]
# APP: the app's module
ENTRYPOINT ["python", "-m", "demo"]
CMD ["serve"]
