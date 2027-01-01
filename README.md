# npd

Deploy small web apps to one server without hand-writing systemd units and
nginx config every time.

`npd` reads a short `npd.toml` from a repository and generates everything the
server needs to run it: a systemd unit, an nginx `location` block, a port, and
a place to keep secrets. Installing an app is one command. So is updating it.

```console
$ npd install pokemon
$ npd list
boggle       -      /boggle/       published     3abb3c25
pokemon      8201   /pokemon/      active        a3f91c2
$ npd update pokemon
pokemon: already up to date
```

## Is this for you?

It is worth being honest about the scope. `npd` is deliberately small and
suits one particular situation:

- **One server**, with systemd and nginx already on it, serving several small
  apps under path prefixes on a single domain.
- **Apps you own**, deployed from git, that each run as a single long-lived
  process — or that build to static files.
- **You are comfortable with systemd and nginx** and want less typing, not an
  abstraction over them. `npd` generates config you can read, and puts it
  where you would have put it yourself.

If you want zero-downtime deploys, multiple servers, containers, rollbacks or
a web UI, use Dokku, Kamal or Coolify. They are better at those things and
`npd` does not try.

## How it works

Three layers, and the middle one is the interesting part:

```
npd.toml ──parse──► AppConfig ──render──► exact file contents ──reconcile──► disk + reloads
```

Rendering is a pure function: given a config and a port it returns the precise
text of every file the app owns. Reconciling diffs that against what is on
disk, writes only what differs, and runs only the reloads those changes
require. Nothing else decides what gets written.

Two consequences worth knowing:

**`npd diff` is free and safe.** It runs the render, diffs it, prints the
result and stops. No writes, no subprocesses. Run it before trusting anything.

**There is no state file.** The generated systemd unit *is* the record. Its
`Environment="PORT=…"` line is where the port assignment lives, its
`NPD_COMMIT` line is the commit the running process was started from, and the
set of installed apps is the set of generated files. Derived state cannot go
stale, and there is no registry that can disagree with reality.

The one exception is small and recoverable: `npd backup` leaves a status file
per app (when it last ran, whether it worked) so `npd list` can show backup
health without a network call. Lose it and nothing is lost; the next backup
writes it again.

## Installing

Requires Python 3.11+ (for `tomllib`). No runtime dependencies.

```console
$ uv tool install git+ssh://git@github.com/gnatpat/npd
```

Then write your [settings file](#configuration), and once per server:

1. Create the directories `npd` writes to, owned by the user your apps run as:

   ```console
   $ sudo mkdir -p /etc/npd/env /etc/npd/systemd /etc/nginx/npd.d /var/www/npd
   $ sudo chown -R "$USER:$USER" /etc/npd /etc/nginx/npd.d /var/www/npd
   $ sudo chmod 700 /etc/npd/env
   ```

2. Add this line inside the `server { … }` block of the site you are adding
   apps to, then reload nginx:

   ```nginx
   include /etc/nginx/npd.d/*.conf;
   ```

   `npd` never edits that file again. Your existing config — static roots,
   error pages, TLS — is left alone, and each app drops a file into
   `npd.d/` instead.

3. Allow the two privileged operations without a password, in
   `/etc/sudoers.d/npd`:

   ```
   <user> ALL=(ALL) NOPASSWD: /usr/bin/systemctl
   <user> ALL=(ALL) NOPASSWD: /usr/sbin/nginx -t
   <user> ALL=(ALL) NOPASSWD: /usr/sbin/nginx -s reload
   ```

   These are the only things `npd` uses `sudo` for. Everything else — git,
   builds, writing config — runs as you.

   Be aware that passwordless `systemctl` is as good as root: anyone with a
   shell as this user can start any command as root through a unit. Never hand
   an unrestricted SSH key for this user to CI; see [Deploy on push](#deploy-on-push).

## Starting an app

On your laptop:

```console
$ npd init garden
garden: wrote .github/workflows/deploy.yml, .gitignore, CLAUDE.md, npd.toml in /home/me/garden
garden: made the private GitHub repo me/garden
garden: gave me/garden the deploy key
next: build the app, commit and push it, then install it on the server:
  ssh -t me@example.com npd install garden
```

This makes the folder, a git repository and starting files for a Python service
with a database and backups; edit or delete what does not fit. `--static` starts
a static site instead. `--no-github` makes only the files, and needs neither `gh`
nor the deploy key.

With no name, inside a git repository, it adds whichever of those files are
missing and never overwrites one, then does the GitHub part: a private repository
if there is no `origin`, and the deploy key either way. Run it like that to
finish off after `--no-github`, or if a GitHub step failed.

It never commits, pushes or installs. If the first push gets to the server before
`npd install` has run, that one deploy fails, and the next one works.

It needs [`gh`](https://cli.github.com), logged in, and the deploy key from
[Deploy on push](#deploy-on-push). `github_user`, `server`, `host_key` and
`deploy_key_file` in your [settings](#configuration) say whose account, which server and which key.

## `npd.toml`

One file at the root of each repository you deploy.

```toml
[app]
name = "pokemon"            # optional, defaults to the repository name
type = "service"            # "service" (default) or "static"
after_install = "invite"    # optional; the command `npd install` ends with

[build]                     # omit if there is nothing to build
workdir = "frontend"
steps = ["npm install", "npm run build"]

[service]
workdir = "server"          # where the start command runs, relative to the repo
start = "uv run uvicorn main:app --host 127.0.0.1 --port $PORT"
health_path = "/"           # optional; must return 2xx after a restart
port = 8151                 # optional; pin a port instead of being assigned one
sandbox = false             # optional; see "Sandboxing" below

[nginx]                     # omit for a service with no public route
path = "/pokemon/"
strip_prefix = true         # see below — this one matters
client_max_body_size = "10m"
access_log = false          # optional; see "Secrets in URLs" below

[backup]                    # omit if there is nothing to back up; see "Backups"
paths = ["$NPD_DATA_DIR"]              # files or folders, copied as they are
sqlite = ["$NPD_DATA_DIR/pokemon.db"]  # SQLite databases, copied with SQLite's
                                       # online backup. It may sit inside a
                                       # folder in `paths`: the safe copy wins
                                       # and its -wal/-shm files are skipped
                                       # from the plain copy.

[dev]                       # optional; overrides [service] for `npd dev`
start = "uv run uvicorn main:app --reload --port $PORT"

[check]                     # optional; see "Checks" below
workdir = "frontend"
steps = ["npm ci", "npx tsc -b"]
tools = { node = "24" }     # what GitHub must install: node, python, uv

[commands]                  # optional; see "An app's own commands" below
invite = "uv run python -m pokemon.people invite"

[env]                       # non-secret, committed
LOG_LEVEL = "info"

[secrets]                   # names and descriptions only, never values
API_TOKEN = "token for the upload endpoint"
# or let npd make the value, and say what to print once it has one:
MCP_TOKEN = { description = "connector token", command = "openssl rand -hex 32", show = "$NPD_PUBLIC_URL/mcp/$MCP_TOKEN" }
```

An absent section means "do not do that": no `[build]`, no build step; no
`[nginx]`, no public route. Any key or table not shown above is an error, so a
typo fails loudly instead of being ignored.

`$PORT` is always present in the environment. `npd` assigns one from 8200–8299
unless you pin it, reads it back out of the generated unit, and never hands
the same port to two apps. `NPD_DATA_DIR` is always present too (see
[Data folders](#data-folders)); like `PORT` and `PATH`, it cannot be set in
`[env]` or `[secrets]`.

### The app's public address

`$NPD_PUBLIC_URL` is filled in inside `[env]` values and a secret's `show`, so
the address is not typed out again in every app:

```toml
[env]
APP_URL = "$NPD_PUBLIC_URL/"      # https://example.com/pokemon/
```

It is the site's address (`site_url` in the [settings](#configuration)) followed by the `[nginx]` path, with no
slash on the end, so write the one you need. Under `npd dev` it is
`http://localhost:<port>`, plus the path with `--prefix`. It is only filled in
where you write it: an app that wants it as a variable names one, as above.
Using it without an `[nginx]` section is an error, since the app then has no
public address.

### `strip_prefix`

This decides one character — the trailing slash on nginx's `proxy_pass` — and
it changes what your app receives:

| `strip_prefix` | a request to `/pokemon/cards` reaches the app as |
|---|---|
| `true` (default) | `/cards` |
| `false` | `/pokemon/cards` |

`X-Forwarded-Prefix` is sent either way, so an app that strips can still build
correct absolute URLs. Getting this backwards breaks every route in the app,
so if you are adopting an app that already works, copy whatever its current
nginx config does rather than guessing — and check it locally first with
`npd dev --prefix`.

### Secrets

`[secrets]` declares names and what they are for, never values. `npd install`
prompts for anything missing and writes `/etc/npd/env/<app>.env` at mode 0600,
which the unit loads with `EnvironmentFile=`. Adding a secret to a repo means
the next `npd update` prompts for it — you do not have to remember to go and
edit a file on the server.

`npd secret set <app> <NAME>` stores a value without waiting to be asked; with
`--stdin` it reads the value from a pipe, for `ssh server npd secret set …`.
Use it *before* pushing the commit that declares a secret without a `command` —
a deploy triggered from CI has no terminal to prompt at, so it would otherwise
fail — and to rotate a value later, which restarts the app if it is already loading secrets.

An entry can be a table instead of a description:

- **`command`** makes the value, so nobody is asked for it. It runs only when
  the secret has no value yet, so later deploys never change it. It runs in the
  clone like a build step (split into words, no shell) and must print one line.
  If it fails, nothing is stored or deployed.
- **`show`** is what to print for the secret, with its own `$NAME` and
  [`$NPD_PUBLIC_URL`](#the-apps-public-address) filled in:
  usually the finished link to paste somewhere. It works for a value you type
  in, too. A secret with a `command` and no `show` prints as its bare value; one
  with neither is never printed. Each line starts with the secret's name.

It is printed when an install, an update or `npd secret set` sets the value, and
only on a terminal, so a deploy on push never puts it in the CI log.
`npd secret show <app>` prints it again whenever you need it.

Locally, `npd dev` reads the same names from a gitignored `.env` in the repo
root and tells you which are missing before it starts anything.

### An app's own commands

`[commands]` names scripts you run on the server now and then, and
`npd run <app> <command>` runs one with the settings the service has: `[env]`,
the secrets, `NPD_DATA_DIR` and `PORT`, in `service.workdir`. Anything after the
command's name is passed on to it, and `npd run <app>` lists them. Each is a bash
command line. It runs as you, outside any [sandbox](#sandboxing).

`after_install` under `[app]` names one for `npd install` to end with, such as
making the first account. It runs on every install, not only the first, so it
must be safe to repeat. With no terminal it isn't run, only named, because what
it prints may be private.

### Secrets in URLs

nginx writes the full URL of every request to its access log, so an app that
takes a token in the URL (`/docs/mcp/<token>`) has it stored there.
`access_log = false` under `[nginx]` stops nginx logging requests to that app.
The app's own output, in `npd logs`, is not affected: hide the token there too.

It does not cover nginx's error log, which still records the URL of a request
that failed because the app could not be reached. Where the client can send the
token in a header instead, prefer that.

### Serving the site root

`path = "/"` is allowed, for the app that serves the whole site. Only one app
can have it, and the server block must not also contain a hand-written
`location /` — nginx rejects the duplicate, which `npd` reports as a failed
`nginx -t` and rolls back. Routes belonging to other apps are more specific, so
they keep winning over `/`, and `error_page` targets are served by it.

### Sandboxing

`sandbox = true` adds a fixed set of systemd hardening lines to the unit. The
app sees an empty `/home` apart from its own clone (which stays writable),
cannot read any app's env file (its own secrets still arrive, because systemd
reads `EnvironmentFile=` first), cannot write anywhere else, cannot gain
privileges, and is capped at 200 MB of memory, 100 processes and half a CPU.

It is meant for small, untrusted-feeling code. Apps whose toolchain lives in
your home directory — `uv run`, nvm's `node` — will not start with it on,
because the sandbox hides that too.

### Static apps

```toml
[app]
name = "boggle"
type = "static"

[build]
steps = ["uv run python make_static.py"]
output = "static"           # directory the build produces

[nginx]
path = "/boggle/"
```

No process, no port, no unit. Builds are published to
`/var/www/npd/<name>-<commit>` and the live symlink is swapped atomically, so
a rebuild never serves a half-copied tree. The build it replaced stays on disk
(older ones are deleted), and `npd list` shows a static app as `published` with
the commit actually being served.

## What an app can rely on

An app needs no code that knows about `npd`. This is everything it is promised,
and what provides it today:

| An app gets | From |
|---|---|
| its start command run, and restarted if it stops | systemd |
| a port to listen on, in `PORT` | the generated unit |
| a public address, and the prefix in `X-Forwarded-Prefix` | nginx |
| a folder that survives deploys, in `NPD_DATA_DIR` | `~/app-data/<app>` |
| settings and secrets as environment variables | the unit and `/etc/npd/env/` |
| its own commands, run with the same settings | `npd run` |
| a health check after each deploy | `npd` |
| a nightly backup of what it names | a systemd timer and restic |

It is also promised that only one copy runs at a time on that folder, which is
what makes SQLite a safe choice.

## Data folders

Every service gets one folder for its data, and is told where it is in
`NPD_DATA_DIR`. Write your database, uploads and anything else you cannot
regenerate there, not into the clone: the clone is code, and `npd` is free to
re-clone it.

- On the server it is `~/app-data/<app>`, created (mode 0700) by `npd install`
  and `npd update` if it is missing. Move the root with `NPD_DATA_ROOT`.
- `npd` never deletes it, except under `npd remove --purge`, which lists it
  and asks first.
- `npd dev` points `NPD_DATA_DIR` at `.npd-data/` in your checkout, so a local
  run never touches real data. **Add `.npd-data/` to the app's `.gitignore`**;
  `npd` creates the folder but does not edit your repository.
- With `sandbox = true` the data folder is bound into the sandbox and stays
  writable, like the clone.
- `$NPD_DATA_DIR` is filled in inside `[env]` values, so an app that takes its
  path from a setting of its own needs no code that knows about `npd`:

  ```toml
  [env]
  DATABASE = "$NPD_DATA_DIR/app.db"
  ```

  That and `$NPD_PUBLIC_URL` are the only variables expanded there
  (`${NPD_DATA_DIR}` works too); any other `$` is passed on as written. Under `npd dev` it is `.npd-data/`. The
  server's `npd` has to be new enough to know this **before** an app relying
  on it is deployed: an older one passes the text through unexpanded.

`npd` does not require an app to use it; an app that keeps data elsewhere
still works, and can say where in `[backup]`.

**Shipping this restarts every app once.** `NPD_DATA_DIR` is a new line in
every generated unit, so each app's unit changes and each app restarts at its
next `npd update`. Apps that do not read the variable are unaffected beyond
the restart.

## Backups

An app with a `[backup]` table gets a nightly backup, sent off the box and
encrypted, with `restic` doing the encrypting, deduplicating and pruning.
`npd` makes consistent copies of what you declared and drives `restic`; it
does not reimplement any of it. Nothing is guessed from file names: what is
not in `[backup]` is not backed up. That is deliberate. Clones, builds and
virtualenvs can all be regenerated, and a backup that quietly includes them is
a bigger, slower backup that nobody checked.

```toml
[backup]
paths = ["$NPD_DATA_DIR"]
sqlite = ["$NPD_DATA_DIR/coach.db"]
```

- `$NPD_DATA_DIR` is the only variable expanded. A relative path is relative
  to the clone (so an app can declare `server/app.db` before its data moves);
  an absolute path is fine.
- At least one of the two lists must be non-empty. Paths are not checked when
  `npd.toml` is parsed, but `npd backup` fails naming any that is missing, and
  makes no snapshot.
- Every declared path must be readable and writable by the service user,
  because backup, restore and the timer all run as that user. `sudo` is still
  only ever used for `systemctl` and `nginx`.
- Use `sqlite` for a live database. Copying a SQLite file while it is being
  written can catch it half done; SQLite's own online backup cannot. A
  database listed in both `paths` and `sqlite` is backed up only by the safe
  copy.
- `npd backup <app> --dry-run` lists every file it would back up and how
  (`safe SQLite copy`, `plain copy`, or `skipped` for the `-wal`/`-shm` files
  that the safe copy already includes). Run it when the overlap above is
  unclear.

An app named `setup` or `list` is rejected, since `npd backup setup` and
`npd backup list` are commands.

### Setting up

Install `restic` (`sudo apt install restic`), then, once per server:

```console
$ npd backup setup
```

It asks for the repository prefix (e.g.
`s3:https://<account>.r2.cloudflarestorage.com/natpat-backups`), the storage
access key id and secret, the encryption password, and optionally a success
URL. Type `generate` at the password prompt to have one made; it is shown once,
and **you must keep it in a password manager**. Without it the backups cannot
be read, by anyone, including you. Running setup again shows what is set (the
secrets masked) and an empty answer keeps each value.

All of that goes in `/etc/npd/backup.env`, a plain `KEY=VALUE` file at mode
0600. `npd backup setup` is only a helper for writing it; you can edit it, or
copy it from another server. The keys are `NPD_BACKUP_REPOSITORY`,
`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `RESTIC_PASSWORD` and optionally
`NPD_BACKUP_SUCCESS_URL`. Any `RESTIC_*` or `AWS_*` variables in your own
shell are ignored, so a stray one cannot point a backup somewhere else.

Each app gets its own repository, `<repository prefix>/<app>`, all under the
one password. Pruning, restoring or a stuck lock on one app never touches
another, and two apps can back up at once.

### The schedule

For each app with `[backup]`, `npd` generates a oneshot service and a timer
(in `/etc/npd/systemd/backup/`, named `npd-backup-<app>`, so they stay out of
the way of app discovery). They are managed like everything else: `npd diff`
shows them, `npd update` creates, changes or removes them as `[backup]`
comes and goes, and `npd remove` removes them.

The timer runs once a night at a time between 01:00 and 05:59 worked out from
the app's name, so apps do not all start together and the time never changes
between deploys. `Persistent=true` runs a night missed while the box was down at
the next boot. The service runs at the lowest CPU and IO priority, waits for
the network, and is stopped after six hours. It carries the deploy's
`NPD_DATA_ROOT`, `NPD_BACKUP_STATE_DIR` and `NPD_BACKUP_ENV_FILE`, so a
backup by the timer looks in the same places the deploy did. Retention is 7
daily, 4 weekly and 12 monthly snapshots, pruned after every backup. There is
no per-app schedule setting.

A deploy enables the timer last, once the app is up. If systemd will not
enable it, the deploy still succeeds and prints a backup warning instead.

The service runs `npd backup <app>` by the path in `NPD_COMMAND`, which
defaults to `~/.local/bin/npd` of the user running `npd` (where
`uv tool install` puts it). If the service user is a different user
(`NPD_USER`), or `npd` is installed somewhere else, set `NPD_COMMAND` to the
real path, or the timer will start a command that does not exist.

### Taking a backup by hand

`npd backup <app>` does what the timer does, and can run any time, for
example before a risky migration. It takes no deploy lock, so a long first
upload does not hold up deploys. Two backups of the same app cannot run at
once; the second says so and exits.

### Knowing when backups stop working

- **`npd list`** has a backup column: how long ago the last run was, `never`,
  or `FAILED` and how long ago. `-` means the app has no `[backup]`.
- **Deploys warn, never fail.** `npd update` and `npd install` print a warning
  if the app's last backup failed, never ran, or last succeeded more than 48
  hours ago (change that with `NPD_BACKUP_WARN_AFTER_HOURS`). From the deploy
  hook it is a GitHub Actions `::warning::` annotation, visible on the run.
  An expired storage key must not stop an urgent fix.
- **An optional success URL**, set in `npd backup setup`, with `{app}` where
  the app's name goes, e.g. `https://hc-ping.com/<key>/{app}?create=1`. `npd`
  requests it after each successful backup. Setup rejects a URL without
  `{app}`: one shared URL would hide a single app that stopped while the rest
  kept succeeding. A service such as healthchecks.io emails you when requests
  stop arriving, which is the only thing here that catches a dead server. How
  late a backup may be before it emails (a few days is sensible, not one missed
  night) is set on that service, not in `npd`. If the URL cannot be reached,
  `npd` warns but the backup still counts as done.

The warnings come from a small status file per app,
`~/.local/state/npd/backup/<app>.json`, kept outside the data folder so it is
never itself backed up or restored over.

### Restoring

```console
$ npd backup list pokemon                  # snapshots, newest first
$ npd restore pokemon                      # the latest
$ npd restore pokemon 3f9a1c0e             # a named one
$ npd restore pokemon --to /tmp/old-pokemon
```

`npd restore <app>` fetches the snapshot, shows each declared path as it is
now against what the snapshot would put there, and asks you to type `yes`. It
needs a terminal (over SSH, use `ssh -t`), so it cannot run from the deploy
hook. Then it stops the app, puts the snapshot's files back, starts the app and
runs the health check, as a deploy does. It takes the deploy lock.

**Restore never deletes.** Everything currently at the declared paths is
moved, not removed, into `<data root>/<app>.before-restore-<date>/`
(e.g. `~/app-data/coach.before-restore-2026-11-08T0930/`), under its original
absolute path, and `npd` prints where. A folder's whole contents move,
including files the snapshot does not have, so each path ends up exactly as
the snapshot had it. A database's `-wal` and `-shm` files move too, because
SQLite would otherwise replay them onto the older restored database and
corrupt it. It is a dated folder under the data root, not next to the data,
since a path like `/blog` has a parent you cannot write to.

To **undo a restore**:

1. Stop the app (`sudo systemctl stop <app>`; a static app has nothing to
   stop).
2. Move the restored files out of the way (or delete them yourself). Leave a
   declared folder itself in place, empty: its parent may not be yours to
   write.
3. Move the *children* of each folder under `<app>.before-restore-<date>/`
   back into the matching emptied folder, not the folder itself, and any
   single declared file back to its path. Skip `snapshot-plain-copies/` if
   it is there: it holds plain copies of a database that an older snapshot
   also carried, not anything that was live.
4. Start the app again (`sudo systemctl start <app>`, service apps only).

Undoing a restore loses anything the app wrote since the restore, unless you
keep the restored files from step 2 and pick it out of them. `npd` refuses to
overwrite anything while restoring, so if it stops partway it says where
things stand and leaves the app stopped.

A restore refuses while a backup of the same app is running (try again when
it finishes), and refuses a snapshot that records the data root itself, or a
folder holding it, since putting that back in place would move every app's
data aside; use `--to` for such a snapshot.

Files go back to the paths **recorded in the snapshot**. If the app's
`[backup]` now declares different ones (its data moved into the data folder,
say), restore lists both and asks before going ahead. Answering no changes
nothing.

`--to <folder>` restores into a separate folder, laid out under its original
paths, without stopping or touching the app. Use it for looking at old data,
fishing one thing out, or moving data by hand after the paths changed. It
refuses to overwrite anything already there.

### On a new server

```console
$ npd backup setup        # or copy /etc/npd/backup.env from the old server
$ npd install coach       # prints a hint if backups exist for it
$ npd restore coach
```

`npd install` only hints; it never restores by itself. The hint appears when
the app has `[backup]`, backups are set up, the repository has snapshots and
none of the app's declared paths exist yet. Your restic password is the one
thing you cannot recover from the box or from the backups, so keep it in a
password manager.

## Commands

```
npd install <name|url>        clone, build, wire up and start
npd update <name> | --all     pull, build, apply changes, restart
npd list [--fetch]            app, port, route, status, commit
npd diff [<name>]             show what would change; writes nothing
npd restart <name>
npd logs <name> [-f]          journalctl for the app
npd run <name> [<command>]    run one of the app's own [commands], or list them
npd secret set <name> <NAME>  prompt for one secret value and store it
                              --stdin reads it from a pipe instead
npd secret show <name>        print the secrets npd.toml says how to show
npd remove <name> [--purge]   take one last backup and uninstall the app, keeping
                              its files; --purge then deletes the clone, secrets
                              and data folder, after confirmation
npd backup setup              once per server: write /etc/npd/backup.env
npd backup <name> [--dry-run] back up one app now; --dry-run lists the files
npd backup list <name>        that app's snapshots
npd restore <name> [<snapshot>] [--to <folder>]
                              put the data back, moving the current data aside

npd init [<name>] [--static] [--no-github]  start a new app, with its GitHub repo
npd dev [--prefix] [--build] [--port N]     run this repo locally
npd check [--github-outputs]                run this repo's [check] steps
```

`npd remove` uninstalls: it stops the app, takes its service, address and nightly
backup away, and keeps the clone, secrets and data, so `npd install` brings it
back as it was. Pushing to its repository does not: `npd update` refuses an app
that is not installed, so that deploy fails. `--purge` also deletes those three. It shows exactly what it will
delete and deletes nothing unless you type `yes`.

Both take one last backup, once the app has stopped, if it has a `[backup]` and
backups are set up. If that backup fails, `remove` warns, and `--purge` deletes
nothing: fix it and run `--purge` again. The question says when the data is not
backed up at all. Secrets never are.

Neither touches the off-box restic repositories, so after a purge `npd install`
and then `npd restore` brings the data back. They are only thinned out when a new
backup runs, so a removed app's stay until you delete them from the storage
provider yourself.

A bare name resolves to `git@github.com:<github_user>/<name>.git`. Full
git URLs work too.

### `npd dev`

Runs an app from a checkout using the same `npd.toml` the server uses. No
systemd, no nginx, no sudo.

`--prefix` is the useful part. Serving an app bare on `localhost:8000` is
exactly the environment where prefix bugs hide: it works locally and breaks on
deploy. With `--prefix`, `npd` puts a small reverse proxy in front that
reproduces what the generated nginx snippet does — the same redirect, the same
prefix stripping, the same forwarded headers — so those bugs surface on your
laptop instead. The proxy and the nginx renderer are driven by the same
config, so they cannot disagree.

## Deploy on push

A push to an app's default branch can run `npd update <app>` on the server
from GitHub Actions, without giving GitHub a shell:

- One SSH key on the server is **locked to `npd-deploy`** (installed alongside
  `npd`). Whatever a client asks for, that key runs `npd-deploy`, which accepts
  a single app name and runs `npd update` on it. It cannot open a shell, run
  anything else, or pass options.
- **Nothing is sent from GitHub** but that name. `npd update` pulls from the
  app's own remote, so a leaked key can only redeploy what is already pushed.
- **The server's host key is pinned** in the workflow instead of trusting
  whatever answers.
- A failed deploy (build, health check, nginx rollback) exits non-zero, so it
  shows up as a failed run with `npd`'s output in the log. Deploys queue, and
  never run at the same time as each other or as an `npd` command you are
  running by hand.

### Once per server

On your laptop, make the key and read the server's host key:

```console
$ ssh-keygen -t ed25519 -N "" -C npd-deploy -f ~/.ssh/npd_deploy
$ ssh <server> cat /etc/ssh/ssh_host_ed25519_key.pub
```

On the server, add one line to `~/.ssh/authorized_keys` — the public key from
`~/.ssh/npd_deploy.pub`, prefixed with the lock:

```
command="/home/<user>/.local/bin/npd-deploy",restrict ssh-ed25519 AAAA… npd-deploy
```

### Once per app

`npd init` does this for a new app (see [Starting an app](#starting-an-app)). By
hand, add `.github/workflows/deploy.yml` to the app's repository:

```yaml
name: deploy
on: [push, workflow_dispatch]
jobs:
  deploy:
    uses: gnatpat/npd/.github/workflows/deploy.yml@main
    with:
      app: crochet
      server: <user>@example.com
      host_key: example.com ssh-ed25519 AAAA…   # hostname + the host key from above
    secrets: inherit
```

and give it the private key:

```console
$ gh secret set NPD_DEPLOY_KEY -R <you>/<repo> < ~/.ssh/npd_deploy
```

Pushes to other branches show up as skipped runs. `workflow_dispatch` adds a
"Run workflow" button for redeploying by hand. Before pushing a commit that declares a new
`[secrets]` entry with no `command`, run `npd secret set <app> <NAME>` on the
server — a deploy has no terminal to
prompt at, so otherwise that first push fails and asks you to run
`npd update <app>` by hand once.

## Checks

`[check]` lists commands that must pass before an app deploys: type checks,
tests, lints. They run where the code is, never on the server:

- **`npd check`** runs them in your checkout, in order, stopping at the first
  failure.
- **On push**, the deploy workflow runs them on GitHub first, and only asks
  the server to deploy if they pass. A failed check shows up as a failed run
  and the server is never contacted.

Put heavy work that is not needed to produce the app here rather than in
`[build]`, which runs on the server next to every other app. Type-checking a
frontend is the usual example: `vite build` does not need `tsc`, and `tsc` can
take more memory than the bundle itself.

GitHub's machine starts with none of your tools, so `tools` names each one and
its version, and the workflow installs exactly those (`actions/setup-node`,
`actions/setup-python`, `astral-sh/setup-uv`). Nothing is guessed from the
repository's files. A step that needs a tool you did not list fails on GitHub
with "command not found".

## When things go wrong

`npd` is built around the idea that a deploy either happens or does not:

- **Bad config** fails before anything is touched.
- **`nginx -t` runs before every reload.** If it fails, every file written in
  that run is restored and nothing is reloaded. A broken render cannot take
  the site down.
- **A failed build** aborts before anything is written, so the old process
  keeps serving, and `npd` tells you the working tree is now ahead of what is
  running. The next `npd update` notices and redeploys — it will not tell you
  everything is fine when it is not.
- **A build cannot take the box down with it.** Build steps run at a low CPU
  priority, are the first thing the kernel kills if memory runs out, and are
  killed (with everything they started) if one runs longer than
  `NPD_BUILD_TIMEOUT` — which then fails like any other build. On a small
  server, also give it swap: a frontend build can briefly need a few hundred
  MB on top of the running apps.
- **Two commands never interleave.** `install`, `update` and `remove` take a
  lock; a second one prints that it is waiting and runs when the first is done.
- **A failed health check** leaves the service running, prints the last lines
  of its journal, and exits non-zero.
- **Files you wrote yourself are never overwritten.** Every generated file
  starts with a `# Managed by npd` header, and anything without it is left
  alone with an error rather than clobbered.
- **`npd` never deletes a clone or a data folder and never runs `git clean`.**
  Only `npd remove --purge` deletes anything, it names exactly what it will
  delete, and it asks first. `npd restore` moves aside what it replaces.

## Configuration

npd's own settings go in `~/.config/npd/config.toml`, on each machine you run it
on:

```toml
github_user = "me"
site_url = "https://example.com"
# Only for `npd init`, so only on your laptop:
server = "me@example.com"
host_key = "example.com ssh-ed25519 AAAA…"
```

These four have no default, and a command that needs one says so. The server needs
the first two: `github_user` to install an app by its bare name, and `site_url`
for `$NPD_PUBLIC_URL`. The rest are only for unusual setups; their defaults assume
you run `npd` as the user that owns the apps.

An environment variable, `NPD_` and the name in capitals (`NPD_SITE_URL`), wins
over the file. Prefer the file: a variable set in your shell does not reach a
deploy on push or the backup timers. An unknown name in the file is an error.

| Setting | Default |
|---|---|
| `github_user` | — whose account a bare app name means |
| `site_url` | — where nginx serves the apps, e.g. `https://example.com` |
| `server` | — where a pushed app deploys to, e.g. `me@example.com` |
| `host_key` | — the server's, as in [Deploy on push](#deploy-on-push) |
| `deploy_key_file` | `~/.ssh/npd_deploy` |
| `user` | the user running `npd` |
| `unit_path` | `~/.local/bin:/usr/local/bin:/usr/bin:/bin` |
| `systemctl` | `/usr/bin/systemctl` |
| `port_range_start` | `8200` |
| `port_range_end` | `8300` (exclusive) |
| `etc_env_dir` | `/etc/npd/env` |
| `etc_systemd_dir` | `/etc/npd/systemd` |
| `nginx_snippet_dir` | `/etc/nginx/npd.d` |
| `static_dir` | `/var/www/npd` |
| `build_timeout` | `600` seconds per build step |
| `data_root` | `~/app-data` (each app's folder is `<root>/<app>`) |
| `command` | `~/.local/bin/npd` — what the backup timer runs |
| `etc_backup_unit_dir` | `/etc/npd/systemd/backup` (under `etc_systemd_dir`) |
| `backup_env_file` | `/etc/npd/backup.env` |
| `backup_state_dir` | `~/.local/state/npd/backup` |
| `backup_warn_after_hours` | `48` |

`--root <dir>` relocates the entire layout under one directory, which is how
the tests run and a convenient way to see what `npd` would do without letting
it near anything real.

## What it does not do

No zero-downtime deploys — restarts are a `systemctl restart`. No rollback;
recovering is `git checkout` and `npd update`. No schema migrations or
other one-time setup: `npd` backs a database up but does not manage it. No
multi-server, no containers, and no scheduling beyond the nightly backup. Apps are served
under path prefixes on one domain; subdomains would need a per-domain include
directory and a `domain` key.

## Development

```console
$ uv sync
$ uv run pytest
```

The two pure layers — config and render — are tested by asserting the exact
text of generated files, so a change to a systemd unit or an nginx block shows
up as a failing string comparison rather than a surprise on a server. The
reconcile layer runs against a temp directory with subprocesses recorded
instead of executed. None of it needs root, a server, or systemd.
