# `npd.toml`

Each repository you deploy has an `npd.toml` at its root. This document lists every key,
then explains the ones that need it.

```toml
[app]
name = "pokemon"            # optional, defaults to the repository's name
type = "service"            # "service" (default) or "static"
after_install = "invite"    # optional; the command an app's first deploy ends with

[build]                     # omit if there is nothing to build
workdir = "frontend"
steps = ["npm install", "npm run build"]
output = "static"           # static apps only: the folder the build produces

[service]
workdir = "server"          # where `start` runs, relative to the repository
start = "uv run --no-sync uvicorn main:app --host 127.0.0.1 --port $PORT"
health_path = "/"           # optional; must return 2xx after a restart
port = 8151                 # optional; pin a port instead of being given one

[nginx]                     # omit for a service with no public address
path = "/pokemon/"
strip_prefix = true         # a wrong value breaks every route in the app
client_max_body_size = "10m"
access_log = false          # optional

[env]                       # settings that aren't secret, committed
LOG_LEVEL = "info"

[secrets]                   # names and descriptions only, not values
API_TOKEN = "token for the upload endpoint"

[backup]                    # omit if there is nothing to back up
paths = ["$NPD_DATA_DIR"]
sqlite = ["$NPD_DATA_DIR/pokemon.db"]

[commands]                  # optional; scripts for `npd run`
invite = "uv run python -m pokemon.people invite"

[dev]                       # optional; used by `npd dev` in place of [service]
start = "uv run uvicorn main:app --reload --port $PORT"

[check]                     # optional; must pass before a deploy
workdir = "frontend"
steps = ["npm ci", "npx tsc -b"]
tools = { node = "24" }     # what GitHub must install: node, python, uv
```

npd skips whatever a missing section would do, and treats a key or table not shown here as
an error. `[backup]` is explained in [backups](backups.md#contents-of-a-backup) and
`[check]` in [deploy on push](deploy-on-push.md#checks).

## Port and data folder

npd sets two variables for each service, and `[env]` and `[secrets]` can't override them:

- `PORT`, from 8200-8299 unless you pin one, which stays the same across deploys
- `NPD_DATA_DIR`, a folder for the app's database, uploads and anything else it can't make
  again
  - On the server this is `/srv/npd/data/<app>`, which only the app can read
  - Under `npd dev` it is `.npd-data/` in the checkout

An app can't write anywhere else, apart from a cache in its `HOME` and `/tmp`, which can be
emptied at any time.

## Build

Each release is built in a folder of its own, as a [user](releases.md#users) that can't see
the app's data. The steps run without a shell, so `&&` and `*` don't work, and they don't get
`[env]` or secrets.

The app can't change its code once it runs, so install its packages in the build and not when
it starts. For a Python app using `uv`, plain `uv run` would try to install them, so use:

```toml
[build]
steps = ["uv sync --frozen --no-dev"]

[service]
start = "uv run --no-sync uvicorn main:app --host 127.0.0.1 --port $PORT"
```

## Variables in `[env]`

npd fills in `$NPD_DATA_DIR` and `$NPD_PUBLIC_URL` inside an `[env]` value, so an app can
take both under names of its own. It passes any other `$` on as written.

```toml
[env]
DATABASE = "$NPD_DATA_DIR/app.db"
APP_URL = "$NPD_PUBLIC_URL/"        # https://example.com/pokemon/
```

`$NPD_PUBLIC_URL` is `site_url` from the [server's settings](server.md#settings) followed by the `[nginx]`
path, with no slash on the end. Under `npd dev` it is `http://localhost:<port>`, plus the
path with `--prefix`. Using it without an `[nginx]` section is an error. Unlike
`NPD_DATA_DIR`, the app doesn't get it as a variable of that name.

## `strip_prefix`

`strip_prefix` decides whether nginx's `proxy_pass` ends with a slash, which changes the
path the app receives:

| `strip_prefix` | a request to `/pokemon/cards` reaches the app as |
|---|---|
| `true` (default) | `/cards` |
| `false` | `/pokemon/cards` |

nginx sends `X-Forwarded-Prefix` either way, so an app that strips can still build correct
links. For an app that already works, copy what its current nginx config does, and check it
with `npd dev --prefix`.

## Secrets

`[secrets]` declares names and what they are for. `npd deploy` asks for any that have
no value. A push has no terminal to ask at, so it fails and prints the line to run for each.

`npd secret set <app> <NAME>` stores a value, and restarts the app if it uses it. Run it
before pushing a commit that declares a new one, and that push works the first time. `--stdin` takes the value
from a pipe:

```console
$ … | npd secret set pokemon API_TOKEN --stdin
```

### Generated secrets

An entry can be a table that says how to make the value and what to print for it:

```toml
[secrets]
MCP_TOKEN = { description = "connector token", command = "openssl rand -hex 32", show = "$NPD_PUBLIC_URL/mcp/$MCP_TOKEN" }
```

- `command` makes the value if there isn't one yet
  - It runs in the new release before the build steps, and must print one line
  - If it fails, npd stores nothing and doesn't deploy
- `show` is what to print, usually a finished link to paste somewhere, and also works for a
  value you type in
  - It can use the secret's own `$NAME` and `$NPD_PUBLIC_URL`
  - Without it, a secret with a `command` prints as its bare value, and others don't print

npd prints these when it sets the value, and only on a terminal, which keeps them out of
GitHub's log. `npd secret show <app>` prints them again.

## App commands

`npd run <app> <command>` runs a script from `[commands]` with the service's `[env]`,
secrets, `NPD_DATA_DIR` and `PORT`, in `service.workdir`. Each script is a bash command
line, and anything after the command's name is passed on to it. It runs as the app's user.

`after_install` names one for the app's first deploy to end with, such as making the first
account. It runs again if you remove the app and bring it back, so it must be safe to repeat.
After a push, npd prints the command for you to run, because its output may be private.

## Static apps

```toml
[app]
type = "static"

[build]
steps = ["uv run python make_static.py"]
output = "static"

[nginx]
path = "/boggle/"
```

A static app has no process or port. nginx serves the output folder of the live release, and
doesn't follow links out of it. `npd list` shows its status as `static`.

## Site root

One app can have `path = "/"`, and serves the rest of the site. Other apps' paths are more
specific, so nginx still picks them first, and `error_page` targets come from this app. The
`server` block must not have a `location /` of its own. nginx refuses two, which npd reports
as a failed `nginx -t` and undoes.

## Access log

nginx writes the full URL of each request to its access log, including a token in a URL such
as `/docs/mcp/<token>`. `access_log = false` stops that for the app. It doesn't cover the
app's own log, or nginx's error log, which records requests that failed because the app was
down. Send a token in a header where the client allows it.
