# Server

npd's setup script prepares a server, and upgrades npd on one. This document covers
running it, letting npd read private repositories, and what it puts where.

You need a server with systemd, nginx and Python 3.12 or newer, such as Ubuntu 24.04 or
26.04, and a login on it that can use `sudo`.

## Setup

1. On your laptop, make the key that GitHub will use, and copy both public keys to the
   server:

   ```console
   $ ssh-keygen -t ed25519 -N "" -C npd-deploy -f ~/.ssh/npd_deploy
   $ scp ~/.ssh/id_ed25519.pub me@example.com:laptop.pub
   $ scp ~/.ssh/npd_deploy.pub me@example.com:
   ```

2. On the server, run the script:

   ```console
   $ curl -fsSLO https://raw.githubusercontent.com/gnatpat/npd/main/src/npd/root/setup.sh
   $ sudo bash setup.sh --allow github.com/me --site https://example.com \
       --laptop-key laptop.pub --deploy-key npd_deploy.pub
   ```

   `--allow` is the account whose repositories may be deployed, and `--site` is where
   nginx serves your apps.

3. Add this line inside the `server { … }` block of your site, and reload nginx. npd
   doesn't edit that file, because each app gets its own file in `npd.d/`.

   ```nginx
   include /etc/nginx/npd.d/*.conf;
   ```

4. On your laptop, install npd and write `~/.config/npd/config.toml`. The host key is in
   `/etc/ssh/ssh_host_ed25519_key.pub` on the server.

   ```console
   $ uv tool install git+https://github.com/gnatpat/npd
   ```

   ```toml
   github_user = "me"
   server = "npd@example.com"
   host_key = "example.com ssh-ed25519 AAAA…"
   ```

`npd list` now answers, with no apps yet. [Backups](backups.md#setup) are set up
separately.

The script installs git, nginx, restic, `uv` and three versions of Python (`--pythons`
chooses others). Anything else a build uses has to be installed by you, such as Node.js
with `sudo apt install nodejs npm`.

## Private repositories

npd fetches over https, so it can read public repositories already. For private ones it
needs a token that can only read:

1. On GitHub, [make a fine-grained personal access token](https://github.com/settings/personal-access-tokens/new?name=npd-server&description=Lets+the+server+download+private+apps&contents=read)
   for the repositories you deploy. Check that its "Contents" permission is read-only. Only
   GitHub's website can make one.
2. On the server, run `sudo nano /srv/npd/home/git-credentials` and put in it:

   ```
   username=me
   password=github_pat_…
   ```

npd can read that file and not change it. When the token expires, deploys of private
repositories fail until you replace it, and the running apps aren't affected.

## Upgrades

Run `setup.sh` again on the server, without options, and `uv tool upgrade npd` on your
laptop. The script keeps your settings, keys and apps. `npd` warns when the two versions
differ.

Running apps keep the service file they started with until they next restart.

## Settings

The server's settings are in `/srv/npd/config.toml`:

| Setting | Meaning | Default |
|---|---|---|
| `allowed_repos` | Accounts whose repositories may be deployed, like `["github.com/me"]` | set by `--allow` |
| `site_url` | Where nginx serves the apps, and the start of `$NPD_PUBLIC_URL` | set by `--site` |
| `port_range_start`, `port_range_end` | The apps' ports; the end isn't used | `8200` and `8300` |
| `backup_warn_after_hours` | How old a backup may be before npd warns | `48` |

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
