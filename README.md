# npd

npd deploys small web apps to one server, so that you don't hand-write systemd
units and nginx config for each one. An app has a short `npd.toml` in its
repository, and pushing to it puts the app online. npd gives each app its own user,
port, data folder and nightly backup, and goes back to the previous version if a new
one doesn't start.

This README covers setting npd up, deploying an app and looking after it. The
reference is in [`npd.toml`](docs/npd-toml.md), [the server](docs/server.md),
[setting up a new one](docs/new-server.md),
[releases](docs/releases.md), [deploy on push](docs/deploy-on-push.md),
[backups](docs/backups.md) and [settings](docs/settings.md).

```console
$ npd list
boggle       -      /boggle/       static        -              3abb3c25f7d1
pokemon      8201   /pokemon/      active        9h ago         a3f91c2e07bd
$ npd deploy pokemon
pokemon: a3f91c2e07bd is already live
```

## Scope

npd suits this situation:

- one server with systemd and nginx, serving several small apps under paths on a
  single domain
- apps you own, deployed from git, that each run as one long-lived process or build
  to static files
- someone comfortable with systemd and nginx, who wants less typing and config they
  can still read

It does not do zero-downtime deploys, several servers, containers, subdomains,
database migrations or scheduled jobs other than the nightly backup. Dokku, Kamal and Coolify are better choices if you need those, or a web UI.

## Setup

npd is two commands. `npd` runs on your laptop, and passes anything about the server on to
`npd-server` there over SSH. This sets up the server, from your laptop:

```console
$ uv tool install git+https://github.com/gnatpat/npd
$ npd setup-server root@203.0.113.7 --site https://example.com
```

[The server page](docs/server.md#setup) has what it does and what it needs. The same command
upgrades npd on the server later.

## First app

`npd init` makes a folder, a git repository, a private GitHub repository and starting
files for a Python service with a database and backups. It needs
[`gh`](https://cli.github.com), logged in.

```console
$ npd init garden
garden: wrote .github/workflows/deploy.yml, .gitignore, CLAUDE.md, npd.toml in /home/me/garden
garden: made the private GitHub repo me/garden
garden: gave me/garden the deploy key
next: build the app, then commit and push it, which puts it online
```

The server needs [a token](docs/server.md#private-repositories) to read private
repositories.

For an app you already have, run `npd init` with no name inside its repository. It adds
the files that are missing, leaves the others alone and then does the GitHub steps. You
can also run it again like that if a step failed. `--static` starts a static site, and
`--no-github` makes only the files.

A working `npd.toml` can be as small as a start command and an address:

```toml
[build]
steps = ["uv sync --frozen --no-dev"]

[service]
start = "uv run --no-sync uvicorn main:app --host 127.0.0.1 --port $PORT"

[nginx]
path = "/garden/"
```

Build steps, secrets, static sites and the other sections are in
[the `npd.toml` reference](docs/npd-toml.md).

## Commands

About the server, run from your laptop:

```
npd deploy                    put the commit you are on online, which must be pushed
npd deploy <app> [<commit>]   the newest commit, or go back to an older one
npd list [--fetch]            app, port, address, status, last backup, commit;
                              --fetch also says how far each is behind
npd diff <app>                show what a deploy would change; changes nothing
npd restart <app>
npd logs <app> [-f] [--build] the app's log, or that of its builds
npd run <app> [<command>]     run one of the app's own commands, or list them
npd secret set <app> <NAME>   ask for a secret and store it; --stdin reads a pipe
npd secret show <app>         print the secrets npd.toml says how to show
npd remove <app> [--purge]    take it offline; --purge also deletes its data

npd setup-server <login>      set up a server, or upgrade npd on one
npd backup setup              once per server, if you skipped it there
npd backup <app> [--dry-run]  back up now, or list what would be
npd backup list <app>         the app's snapshots
npd restore <app> [<snapshot>] [--to <folder>]
                              put the data back, moving the current data aside
```

About the repository you are in:

```
npd init [<name>] [--static] [--no-github]  start a new app
npd dev [--prefix] [--build] [--port N]     run this repository's app
npd check                                   run this repository's checks
```

`npd deploy` also takes a repository, as `garden` or `github.com/me/garden`, which is how
to put an app online by hand for the first time. It then asks for the app's secrets.

## Local development

`npd dev` runs the app in your checkout from the same `npd.toml`, without systemd or
nginx. It reads secrets from a gitignored `.env`, and lists any that are missing
before it starts. `NPD_DATA_DIR` is `.npd-data/` in the checkout, which should be in the
app's `.gitignore` (`npd init` adds it).

Use `npd dev --prefix` before deploying. An app that works at `localhost:8000` can still
break under `/garden/`, and with `--prefix` a small proxy applies the same redirect,
prefix stripping and headers as the generated nginx config.

## Deploy on push

Every push to an app's default branch deploys it, including the first. GitHub Actions runs
the app's checks, then asks the server to deploy that commit, with an SSH key that can ask
for nothing else. A failed deploy shows up as a failed run, with npd's output in the log.

`npd init` [sets this up](docs/deploy-on-push.md) for each app.

## Checks

`[check]` lists the type checks, tests and lints that must pass before an app deploys:

```toml
[check]
steps = ["uv run pytest -q"]
tools = { uv = "0.13.0" }       # what GitHub must install: node, python, uv
```

A push runs them on GitHub, and contacts the server only if they pass. `npd check` runs
them in your checkout. Put heavy work that isn't needed to produce the app here, because
`[build]` runs on the server alongside the other apps.

## Backups

An app with a `[backup]` table gets a nightly backup, encrypted and sent off the server
with [restic](https://restic.net):

```toml
[backup]
paths = ["$NPD_DATA_DIR"]
sqlite = ["$NPD_DATA_DIR/garden.db"]    # copied safely while in use
```

It contains only what `[backup]` names, so not the app's secrets. `npd list` shows the
age of each app's last backup, and a deploy warns if they have stopped working.

```console
$ npd backup list garden
$ npd restore garden              # the latest, or name a snapshot
```

A restore shows what will change, asks first, and moves the current data aside.
[The backups page](docs/backups.md) covers setup, monitoring and moving to a new server.

## Removal

| | `npd remove` | `npd remove --purge` |
|---|---|---|
| Service, address, nightly backup and code | removed | removed |
| Last backup, for an app with `[backup]` | taken, and nothing is deleted if it fails | the same |
| Secrets and data on the server | kept | deleted, after you type `yes` |
| Backups off the server | kept | kept |
| Getting the app back | push, or `npd deploy` | the same, then enter the secrets and `npd restore` |

Before a purge, npd says how many files it will delete and whether they are backed up
anywhere.

A push always puts an app online, so one to a removed app's repository brings it back. To
stop that, turn off its workflow:

```console
$ gh workflow disable deploy.yml -R me/garden
```

Old backups stay until you delete them from the storage yourself.

## App environment

An app needs no code that knows about npd. It gets:

| An app gets | From |
|---|---|
| its start command run, and restarted if it stops | systemd |
| a port to listen on, in `PORT` | npd |
| a public address, and the prefix in `X-Forwarded-Prefix` | nginx |
| a folder that survives deploys, in `NPD_DATA_DIR` | `/srv/npd/data/<app>` |
| settings and secrets as environment variables | npd |
| its own commands, run with the same settings | `npd run` |
| a health check after each deploy | npd |
| a nightly backup of what it names | a systemd timer and restic |

One copy of the app runs at a time, which makes SQLite a safe choice. The
app can write only to `NPD_DATA_DIR`, a cache in its `HOME`, and `/tmp`. Everything it
needs to run has to be installed by `[build]`.

## Failures

- A mistake in `npd.toml`, including an unknown key, stops the deploy before anything
  changes
- A failed build leaves the old version running
- A version that doesn't answer is replaced by [the previous one](docs/releases.md#steps),
  and the deploy fails with the end of the app's log
- nginx checks its whole config before each reload, and npd puts back the old file if it
  refuses
- Commands that change an app take a lock, so a second one waits for the first
- Generated nginx files start with `# Managed by npd`, and npd refuses to overwrite a file
  without that line
- Only `npd remove --purge` deletes an app's data

## Contributing

```console
$ uv sync
$ uv run pytest
```

The tests need no root, server or systemd. They compare the exact text of generated
files, and run the rest in a temporary folder, with a stand-in for systemd and nginx.
