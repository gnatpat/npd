# Server

`npd setup-server` prepares a server from your laptop, and upgrades npd on one. This
document covers running it, letting npd read private repositories, and what it puts where.

You need a server with systemd and Python 3.12 or newer, such as Ubuntu 24.04 or 26.04, and
a login on it that is root or can use `sudo`. The root password of a new server is enough.

## Setup

```console
$ uv tool install git+https://github.com/gnatpat/npd
$ npd setup-server root@203.0.113.7 --site https://example.com
```

`--site` is where nginx serves your apps. npd shows what it will do and asks before changing
anything. It then asks for [a GitHub token](#private-repositories), installs npd, and offers
to set up [backups](backups.md#setup). It writes [the laptop's settings](settings.md) too. If
they name another server, your commands keep going there unless you say otherwise, and the new
server's settings are saved in a file of their own.

It can be stopped and run again at any point, and only asks for what is missing.
What the installers print is in `/var/log/npd-setup.log` on the server, which only root can read.

npd uses two keys from your laptop, and copies only their public halves:

- **Yours**, which ends up able to run npd's commands and nothing else. It is the one `ssh`
  would use, or the one you name with `--laptop-key`. Another laptop's key is added beside it
- **GitHub's**, which can only ask for a deploy. It is `~/.ssh/npd_deploy`, which npd makes if
  it isn't there, or the one you name with `--deploy-key`

To take a laptop's access away, delete its line from `/srv/npd/home/.ssh/authorized_keys`.

The setup installs git, nginx, restic, `uv` and three versions of Python. Anything else a build
uses has to be installed by you, such as Node.js with `sudo apt install nodejs npm`. It doesn't
set up a firewall, or change how you log in as root or yourself:
[a new server](new-server.md) has those steps.

### nginx

If no nginx site is for your address, npd makes one, which is yours to change from then on. It
never edits one that is there. If yours is missing this line, npd waits while you add it inside
the `server { … }` block:

```nginx
include /etc/nginx/npd.d/*.conf;
```

Once your domain points at the server, add `--https` to have
[certbot](https://certbot.eff.org) get a certificate and change the site to use it. This is the
one option that edits a site you wrote. The certificate comes from Let's Encrypt: npd asks for an
email address for them, which is optional, and using `--https` agrees to their terms.

### By hand

The part that runs on the server is
[one script](../src/npd/root/setup.sh), which you can also copy there and run yourself. Its first
lines show how, and `bash setup.sh --help` lists every option, such as `--pythons` for other
versions of Python.

## Private repositories

npd fetches over https, so it can read public repositories already. For private ones it
needs a token that can only read, which `npd setup-server` asks for. Its link fills in GitHub's
form, and you choose the repositories and the expiry date. npd checks that the token can read a
private repository and can't push to it.

`npd list` warns you in the two weeks before the token expires. To replace it:

```console
$ npd setup-server root@203.0.113.7 --replace-github-token
```

npd can read the token on the server, in `/srv/npd/home/git-credentials`, and not change it.
After it expires, deploys of private repositories fail until you replace it, and the running
apps aren't affected.

## Upgrades

```console
$ uv tool upgrade npd
$ npd setup-server root@203.0.113.7
```

`npd` warns when the laptop's version and the server's differ. An upgrade waits for a deploy that
is running, and keeps your settings, keys and apps. It doesn't restart the apps, which keep the
service file they started with until they next restart.

## Settings

The server's settings are in `/srv/npd/config.toml`:

| Setting | Meaning | Default |
|---|---|---|
| `allowed_repos` | Accounts whose repositories may be deployed, like `["github.com/me"]` | set by `--allow` |
| `site_url` | Where nginx serves the apps, and the start of `$NPD_PUBLIC_URL` | set by `--site` |
| `port_range_start`, `port_range_end` | The apps' ports; the end isn't used | `8200` and `8300` |
| `backup_warn_after_hours` | How old a backup may be before npd warns | `48` |
| `github_token_expires` | When `npd list` should warn about the GitHub token: a date, or `never` | set with the token |

Each app gets at most 30% of the memory, 256 processes and one CPU, and a build gets half
the memory, two CPUs and 15 minutes. You can change a limit for one app on the server:

```console
$ sudo systemctl edit npd-app@garden
[Service]
MemoryMax=1G
```

## Files

| Where | What |
|---|---|
| `/srv/npd/apps/<app>/` | the app's [releases](releases.md#folders) and secrets |
| `/srv/npd/data/<app>/` | the app's data, which only the app can read |
| `/srv/npd/work/<app>/` | copies for a backup, and what a restore moved aside |
| `/srv/npd/state/` | npd's lock, backup settings and the result of each app's last backup |
| `/srv/npd/repos/` | npd's own copies of the repositories |
| `/etc/nginx/npd.d/<app>.conf` | the app's nginx config |
| `/etc/systemd/system/npd-*` | the services every app shares |
| `/opt/npd/` | npd itself, and the Pythons that apps use |
