# Development

## Local development

Backend (Python ≥3.11):

```bash
cd backend
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
MANGARR_ALLOW_UNAUTHENTICATED_BROWSER=true .venv/bin/uvicorn mangarr.main:app --port 6996 --reload
```

Frontend (Node 20.19+ or 22.12+, as required by Vite 8):

```bash
cd frontend
npm install
npm run dev        # Vite dev server on :5173, proxies API to :6996
```

Dependabot opens weekly update PRs for backend dependencies, frontend
dependencies, Docker base images, and GitHub Actions. Each update goes
through review and CI before merging.

Tests:

```bash
cd backend && .venv/bin/python -m pytest
```

The catalog's own code (`backend/mangarr/catalog/`) never imports the rest of
the app, so its tests also run without the app's dependencies:
`python -m pytest --noconftest tests/test_catalog.py tests/test_catalog_reconcile.py …`.
The split-chapter rules are off by default (`reconcile.AUTO_SPLIT`); their tests
switch them on with the `auto_split` fixture.

To run the suite inside the built image, with a progress line about every 80
tests:

```bash
docker run --rm -t --user root --entrypoint sh -v "$PWD":/repo:ro mangarr-dev -c \
  "pip install -q --root-user-action=ignore --disable-pip-version-check pytest pytest-asyncio respx pytest-timeout && \
   cp -r /repo /tmp/r && cd /tmp/r/backend && \
   PYTHONUNBUFFERED=1 PYTHONPATH=/tmp/r/backend python -m pytest -p no:warnings --timeout=120 -q -rfE \
     --deselect tests/test_app_version.py 2>&1 | tee /tmp/t.log | grep --line-buffered -oE '\[ *[0-9]+%\]$'; \
   tail -25 /tmp/t.log"
```

`npm run build` writes the production bundle to `backend/static/`, which the
FastAPI app serves when present.

## Performance baseline

`scripts/perf_baseline.py` measures the slow paths named in the performance
review on a fake library built in a temporary folder (your data is never
touched). Run it on a branch and on `dev` and compare:

```sh
python scripts/perf_baseline.py                              # 300 series x 150 chapters
python scripts/perf_baseline.py --series 1000 --archives 1000 --json before.json
python scripts/perf_baseline.py --library /mnt/share/tmp      # duplicate check on a network share
```

Each line reports the median time, queries to mangarr.db, catalog.db opens and
(for the file check) `open`/`stat`/`lstat` calls. Times are for comparing code
versions on the same machine, not real-library timings; the counts are the
same everywhere.

Outgoing web requests are counted in the running app (`request_stats.py`):
once an hour the log gets a "Source requests, last 60 min" summary with one
line per site, and `GET /api/v1/system/requests` returns the current hour and
the totals since start. Use these before changing how often sources are
asked for chapters.

## Backend dependency lock

`backend/requirements.txt` is the pinned dependency lock file for the backend, which also pins the build backend.
The Docker image verifies hashes from this lock file and from
`backend/requirements-pip.txt`, which pins the installer. Local development
installs (`pip install -e '.[dev]'`) and CI resolve dependencies from the
ranges in `pyproject.toml`.

To refresh the lock file after changing `pyproject.toml` dependencies, run:

```bash
scripts/lock-backend.sh
```

This runs `pip-compile` inside the runtime Python container (requires Docker, or
`CONTAINER=podman`). Commit the resulting `backend/requirements.txt` with your
changes.

## App versions

The **Build and publish Docker image** workflow publishes to GitHub Container
Registry (`ghcr.io/undergo6-commits/mangarr`) on every push to `main`, on `v*`
tags, and on manual runs. Pushes to `main` are tagged `latest` and
`sha-<commit>`; `v*` tags are published under that tag. Builds from `main`
automatically increment the patch version for each main-branch commit after the
latest explicit version change. A merged PR counts
once when merged with a merge commit or squash merge; a rebase merge counts each
commit added to `main`. The version is calculated from Git history, so rerunning
the same build keeps the same version and needs no bot commits or write token.
The image's app/API version uses this calculated version. Existing `v*` tag
builds continue to use the tag as their version.

To choose a version manually, run this from the repository root:

```bash
python3 scripts/version.py set 1.2.0
```

Commit the resulting `backend/VERSION`, `frontend/package.json`, and
`frontend/package-lock.json` changes and merge them into `main`. That merge builds
as exactly `1.2.0`; subsequent main commits build as `1.2.1`, `1.2.2`, and so on.
Choose a version higher than the latest published version to keep versions
increasing. `backend/VERSION` is the release baseline; local installs use that
baseline unless a build supplies `MANGARR_BUILD_VERSION`. The frontend package
versions track the manually selected baseline.

Run `python3 scripts/version.py check` to confirm that `backend/VERSION`,
`frontend/package.json`, and `frontend/package-lock.json` agree. The backend
tests run this check to ensure the working tree stays consistent.

Run `python3 scripts/version.py show` to inspect the version for `HEAD`, or add
`--revision <commit>` to inspect another commit. This requires a full Git clone;
CI checks out the complete history. Avoid rewriting `main` history, since the
commit count determines the patch increment.

## Continuous integration

The **Tests** workflow runs on every pull request and on pushes to `main`:
backend tests on Python 3.11 and 3.12, and the frontend unit tests, TypeScript
compilation and production build. Backend runtime dependencies are constrained
to the versions pinned in `backend/requirements.txt`, so CI tests the same
versions the Docker image installs.

The Dockerfile pins the Node and Python base images by digest so rebuilds use
the same base images. To update one, run
`docker buildx imagetools inspect <image:tag>` and replace its digest.

## Building the image locally

```bash
docker build -f docker/Dockerfile -t mangarr-dev .
```

Point your Compose file's `image:` at the local tag to run it.

The Dockerfile installs the locked, hash-checked dependencies in their own layer
before copying the source, so a rebuild after a code change reuses that layer
and takes seconds. Old layers pile up as build cache; clear it now and then with
`docker builder prune -f --keep-storage 2GB`.

