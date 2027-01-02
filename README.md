# npd

npd deploys small web apps to one server, so that you don't hand-write systemd
units and nginx config for each one. An app has a short `npd.toml` in its
repository, and npd generates its systemd unit, nginx `location` block, port, data
folder, secrets file and nightly backup from that.

This README covers setting npd up, deploying an app and looking after it. The
reference is in [`npd.toml`](docs/npd-toml.md),
[deploy on push](docs/deploy-on-push.md), [backups](docs/backups.md) and
[settings](docs/settings.md).

```console
$ npd install pokemon
$ npd list
boggle       -      /boggle/       published     -              3abb3c25
pokemon      8201   /pokemon/      active        9h ago         a3f91c2e
$ npd update pokemon
pokemon: already up to date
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
database migrations or scheduled jobs other than the nightly backup. A restart is a
`systemctl restart`, and going back to an old version is a `git revert` and another
deploy. Dokku, Kamal and Coolify are better choices if you need those, or a web UI.

## Server setup

You need Python 3.12 or newer, [`uv`](https://docs.astral.sh/uv/), git, systemd and
nginx. npd has no other dependencies.

1. Install npd as the user your apps will run as:

   ```console
   $ uv tool install git+https://github.com/gnatpat/npd
   ```

2. Create the folders it writes to, owned by that user:

   ```console
   $ sudo mkdir -p /etc/npd/env /etc/npd/systemd /etc/nginx/npd.d /var/www/npd
   $ sudo chown -R "$USER:$USER" /etc/npd /etc/nginx/npd.d /var/www/npd
   $ sudo chmod 700 /etc/npd/env
   ```

3. Add this line inside the `server { … }` block of your site, and reload nginx. npd
   doesn't edit that file again, because each app gets its own file in `npd.d/`.

   ```nginx
   include /etc/nginx/npd.d/*.conf;
   ```

4. Allow that user to run `systemctl` and two nginx commands without a password, in
   `/etc/sudoers.d/npd`. npd runs everything else as you.

   ```
   <user> ALL=(ALL) NOPASSWD: /usr/bin/systemctl
   <user> ALL=(ALL) NOPASSWD: /usr/sbin/nginx -t
   <user> ALL=(ALL) NOPASSWD: /usr/sbin/nginx -s reload
   ```

   Passwordless `systemctl` is as good as root, because a unit can run any command as
   root. Don't give CI an unrestricted SSH key for this user.
   [Deploy on push](#deploy-on-push) uses a locked one.

5. Write `~/.config/npd/config.toml`, with your GitHub account and your site's
   address:

   ```toml
   github_user = "me"
   site_url = "https://example.com"
   ```

[Deploy on push](docs/deploy-on-push.md#server-key) and
[backups](docs/backups.md#setup) each need setting up once per server too, if you
want them.

## First app

Install npd on your laptop in the same way. Its `config.toml` needs the two lines
above and two more, for the server your apps deploy to:

```toml
server = "me@example.com"
host_key = "example.com ssh-ed25519 AAAA…"     # see docs/deploy-on-push.md
```

`npd init` then makes a folder, a git repository, a private GitHub repository and
starting files for a Python service with a database and backups. It needs
[`gh`](https://cli.github.com), logged in, and the
[deploy key](docs/deploy-on-push.md#server-key).

```console
$ npd init garden
garden: wrote .github/workflows/deploy.yml, .gitignore, CLAUDE.md, npd.toml in /home/me/garden
garden: made the private GitHub repo me/garden
garden: gave me/garden the deploy key
next: build the app, commit and push it, then install it on the server:
  ssh -t me@example.com npd install garden
```

You commit, push and install yourself. A push that arrives before `npd install` has
run fails to deploy, and later ones work.

For an app you already have, run `npd init` with no name inside its repository. It adds
the files that are missing, leaves the others alone and then does the GitHub steps. You
can also run it again like that if a step failed. `--static` starts a static site, and
`--no-github` makes only the files.

A working `npd.toml` can be as small as a start command and an address:

```toml
[service]
start = "uv run uvicorn main:app --host 127.0.0.1 --port $PORT"

[nginx]
path = "/garden/"
```

Build steps, secrets, static sites and the other sections are in
[the `npd.toml` reference](docs/npd-toml.md).

## Commands

On the server:

```
npd install <repo|url>        clone, build, wire up and start
npd update <name> | --all     pull, build, apply changes, restart
npd list [--fetch]            app, port, address, status, last backup, commit;
                              --fetch also says how far each is behind
npd diff [<name>]             show what would change; writes nothing
npd restart <name>
npd logs <name> [-f]          journalctl for the app
npd run <name> [<command>]    run one of the app's own commands, or list them
npd secret set <name> <NAME>  ask for a secret and store it; --stdin reads a pipe
npd secret show <name>        print the secrets npd.toml says how to show
npd remove <name> [--purge]   uninstall; --purge also deletes its files

npd backup setup              once per server
npd backup <name> [--dry-run] back up now, or list what would be
npd backup list <name>        the app's snapshots
npd restore <name> [<snapshot>] [--to <folder>]
                              put the data back, moving the current data aside
```

On your laptop:

```
npd init [<name>] [--static] [--no-github]  start a new app
npd dev [--prefix] [--build] [--port N]     run this repository's app
npd check                                   run this repository's checks
```

`npd install` takes the name of the **repository** and clones
`git@github.com:<github_user>/<repo>.git`, or takes a full git URL. The other commands
take the name of the **app**, which can differ if `npd.toml` sets one.

## Local development

`npd dev` runs the app in your checkout from the same `npd.toml`, without systemd, nginx
or sudo. It reads secrets from a gitignored `.env`, and lists any that are missing
before it starts. `NPD_DATA_DIR` is `.npd-data/` in the checkout, which should be in the
app's `.gitignore` (`npd init` adds it).

Use `npd dev --prefix` before deploying. An app that works at `localhost:8000` can still
break under `/garden/`, and with `--prefix` a small proxy applies the same redirect,
prefix stripping and headers as the generated nginx config.

## Deploy on push

A push to an app's default branch can run `npd update <app>` on the server from GitHub
Actions. GitHub holds an SSH key that is locked to one program, which accepts an app's
name and has the server pull the code itself. A failed deploy shows up as a failed run,
with npd's output in the log.

`npd init` sets this up for each app once the server has
[its key](docs/deploy-on-push.md#server-key).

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
| Service, address and nightly backup | removed | removed |
| Last backup, for an app with `[backup]` | taken; a failure is a warning | taken; a failure stops the purge |
| Code, secrets and data on the server | kept | deleted, after you type `yes` |
| Backups off the server | kept | kept |
| Getting the app back | `npd install` | `npd install`, enter the secrets, `npd restore` |

Before a purge, npd lists what it will delete and says if the data isn't backed up
anywhere.

A push to a removed app's repository fails to deploy, and the error says to run
`npd install`. Delete the workflow or archive the repository to stop the attempts. Old
backups stay until you delete them from the storage yourself.

## App environment

An app needs no code that knows about npd. It gets:

| An app gets | From |
|---|---|
| its start command run, and restarted if it stops | systemd |
| a port to listen on, in `PORT` | the generated unit |
| a public address, and the prefix in `X-Forwarded-Prefix` | nginx |
| a folder that survives deploys, in `NPD_DATA_DIR` | `~/app-data/<app>` |
| settings and secrets as environment variables | the unit and `/etc/npd/env/` |
| its own commands, run with the same settings | `npd run` |
| a health check after each deploy | npd |
| a nightly backup of what it names | a systemd timer and restic |

One copy of the app runs at a time, which makes SQLite a safe choice. Keep data in
`NPD_DATA_DIR` and not in the clone, because the clone is code that can be made again.

## Design

npd parses `npd.toml`, renders the exact text of each file the app should have, and
compares that with what is on disk. It writes the files that differ and does the reloads
those need. Rendering is a pure function, so the same config and port give the same
files, and `npd diff` can show you the result without writing anything.

The generated systemd unit is the record of what is installed. It holds the app's port
and the commit it was started from, so there is no separate state file to go out of
date. The exception is a small file per app recording its last backup, which the next
backup writes again if it is lost.

`npd --root <dir> …` puts the whole layout under one folder, so you can see what npd
would do without it touching the real one.

## Failures

- A mistake in `npd.toml`, including an unknown key, stops the deploy before anything
  changes
- A failed build leaves the old version running, and the next `npd update` tries again
- Builds run at low priority, are the first thing killed if memory runs out, and stop
  after ten minutes a step (`build_timeout`)
  - A small server should have swap too, as a frontend build can briefly need a few
    hundred MB
- `nginx -t` runs before each reload, and if it fails npd puts back the files it wrote
  and doesn't reload
- A failed health check fails the deploy and prints the end of the app's log, and leaves
  the app running
- Commands that change an app take a lock, so a second one waits for the first
- Generated files start with `# Managed by npd`, and npd refuses to overwrite a file
  without that line
- Only `npd remove --purge` deletes an app's code or data

## Contributing

```console
$ uv sync
$ uv run pytest
```

The tests need no root, server or systemd. They compare the exact text of generated
files, and run the rest in a temporary folder with commands recorded instead of run.
