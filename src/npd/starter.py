"""The files `npd init` starts an app with. Pure text.

They belong to the app once written, so they carry no managed header and npd
never rewrites them. Anything that should stay the same across apps lives in
npd's reusable workflow instead, which each app's deploy.yml only calls.
"""

import re

from npd import settings

_SERVICE_TOML = """\
# Deployment config for npd — https://github.com/gnatpat/npd

[app]
name = "{name}"

[build]
# Runs for each release, in a folder of its own. The app can't write there once it
# runs, so everything it needs is installed here.
steps = ["uv sync --frozen --no-dev"]

[service]
start = "uv run --no-sync uvicorn {module}.app:app --host 127.0.0.1 --port $PORT"
# Leave it open without a password, and have it read the database, so that a
# 200 after a deploy proves the app can open it.
health_path = "/health"

[nginx]
path = "/{name}/"
# nginx strips "/{name}" before the app sees a request: every route is at the
# root, and every URL in a page must be relative.
strip_prefix = true

[check]
# Every push runs these on GitHub first; a failure stops the deploy. Run the
# same ones here with `npd check`.
steps = ["uv run pytest -q"]
tools = {{ uv = "latest" }}

[dev]
start = "uv run uvicorn {module}.app:app --reload --host 127.0.0.1 --port $PORT"

# If the app keeps no data, delete [env] and [backup].
[env]
# $NPD_DATA_DIR is the one place the app can write, and a deploy never touches it.
# Under `npd dev` it is .npd-data/ in this repo.
DATABASE = "$NPD_DATA_DIR/{name}.db"

[backup]
# Nightly. A live database goes under `sqlite` as well, so SQLite makes that
# copy: a plain copy can be torn by a write.
paths = ["$NPD_DATA_DIR"]
sqlite = ["$NPD_DATA_DIR/{name}.db"]
"""

_STATIC_TOML = """\
# Deployment config for npd — https://github.com/gnatpat/npd

[app]
name = "{name}"
type = "static"

[build]
# The folder that is published. If something has to build it, add
# steps = ["..."].
output = "static"

[nginx]
path = "/{name}/"
"""

_WORKFLOW = """\
# After a push to the default branch: runs the [check] steps in npd.toml, then
# redeploys {name} if they passed. See "Deploy on push" in
# https://github.com/gnatpat/npd
name: deploy
on: [push, workflow_dispatch]
jobs:
  deploy:
    uses: gnatpat/npd/.github/workflows/deploy.yml@main
    with:
      server: {server}
      host_key: {host_key}
    secrets: inherit
"""

_GITIGNORE = """\
.env
.npd-data/
*.db
*.db-wal
*.db-shm
*.db.bak-*
*.bak.db
__pycache__/
*.pyc
.venv/
node_modules/
"""

_CLAUDE_MD = """\
# Working on this repo

Deployed with [npd](https://github.com/gnatpat/npd). `npd.toml` is the whole
deploy config, and pushing to the default branch deploys. Use the `npd` skill, or
npd's README, for how it works: its rules are not repeated here, where they would
go out of date.

- `npd dev --prefix` runs the app the way the server does.
- `npd check` runs what GitHub runs before a deploy.
"""


def _module(name: str) -> str:
    """The Python module an app of this name would have."""
    module = re.sub(r"\W", "_", name)
    return f"app_{module}" if module[0].isdigit() else module


def starter_files(name: str, *, static: bool = False) -> dict[str, str]:
    """Each starting file's path in the repo, and its text."""
    return {
        "npd.toml": (_STATIC_TOML if static else _SERVICE_TOML).format(
            name=name, module=_module(name)
        ),
        ".github/workflows/deploy.yml": _WORKFLOW.format(
            name=name, server=settings.required("SERVER"), host_key=settings.required("HOST_KEY")
        ),
        ".gitignore": _GITIGNORE,
        "CLAUDE.md": _CLAUDE_MD,
    }
