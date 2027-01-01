# `npd.toml`

Each repository you deploy has an `npd.toml` at its root. This document lists every key,
then explains the ones that need it.

```toml
[app]
name = "pokemon"            # optional, defaults to the repository's name
type = "service"            # "service" (default) or "static"
after_install = "invite"    # optional; the command `npd install` ends with

[build]                     # omit if there is nothing to build
workdir = "frontend"
steps = ["npm install", "npm run build"]
output = "static"           # static apps only: the folder the build produces

[service]
workdir = "server"          # where `start` runs, relative to the repository
start = "uv run uvicorn main:app --host 127.0.0.1 --port $PORT"
health_path = "/"           # optional; must return 2xx after a restart
port = 8151                 # optional; pin a port instead of being given one
sandbox = false             # optional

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
  - On the server this is `~/app-data/<app>`, readable only by its owner
  - Under `npd dev` it is `.npd-data/` in the checkout

An app can keep its data elsewhere, and name that place in `[backup]`.

## Variables in `[env]`

npd fills in `$NPD_DATA_DIR` and `$NPD_PUBLIC_URL` inside an `[env]` value, so an app can
take both under names of its own. It passes any other `$` on as written.

```toml
[env]
DATABASE = "$NPD_DATA_DIR/app.db"
APP_URL = "$NPD_PUBLIC_URL/"        # https://example.com/pokemon/
```

`$NPD_PUBLIC_URL` is `site_url` from the [settings](settings.md) followed by the `[nginx]`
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

`[secrets]` declares names and what they are for. `npd install` asks for any that have no
value and keeps them in `/etc/npd/env/<app>.env`, readable only by its owner. `npd update`
asks for ones added later.

`npd secret set <app> <NAME>` stores a value at any time, and restarts the app if it
already uses secrets. Use it to change a value, or before pushing a commit that declares a
new one, because a deploy from GitHub has no terminal to ask at. `--stdin` takes the value
from a pipe:

```console
$ … | ssh <server> npd secret set pokemon API_TOKEN --stdin
```

### Generated secrets

An entry can be a table that says how to make the value and what to print for it:

```toml
[secrets]
MCP_TOKEN = { description = "connector token", command = "openssl rand -hex 32", show = "$NPD_PUBLIC_URL/mcp/$MCP_TOKEN" }
```

- `command` makes the value if there isn't one yet
  - It runs in the clone without a shell, and must print one line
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
line, and anything after the command's name is passed on to it. It runs as you, outside any
[sandbox](#sandbox).

`after_install` names one for `npd install` to end with, such as making the first account.
It runs on every install, so it must be safe to repeat. Without a terminal, npd prints its
name and doesn't run it, because its output may be private.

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

A static app has no process, port or unit. npd publishes each build to its own folder,
`/var/www/npd/<name>-<commit>`, and then switches a link to it, so visitors don't see a
half-copied build. It keeps the previous build and deletes older ones. `npd list` shows
`published` and the commit being served.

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

## Sandbox

`sandbox = true` is for small apps you don't fully trust. It limits the app in these ways:

- `/home` looks empty apart from the app's own clone and data folder, which are the only
  places it can write
- it can't read any app's secrets file, though its own secrets still reach it
- it can't gain privileges
- it gets at most 200 MB of memory, 100 processes and half a CPU

An app whose tools live in your home folder, such as `uv run` or nvm's `node`, doesn't start
in the sandbox.
