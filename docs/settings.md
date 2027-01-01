# Settings

npd reads its own settings from `~/.config/npd/config.toml` on each machine you run it on.
This document lists them and their defaults.

```toml
github_user = "me"
site_url = "https://example.com"
# Only for `npd init`, so only on your laptop:
server = "me@example.com"
host_key = "example.com ssh-ed25519 AAAA…"
```

These four have no default, and a command that needs a missing one says so:

| Setting | Meaning |
|---|---|
| `github_user` | The account that a bare repository name belongs to |
| `site_url` | Where nginx serves the apps, and the start of `$NPD_PUBLIC_URL` |
| `server` | Where a pushed app deploys to |
| `host_key` | The server's [host key](deploy-on-push.md#server-key) |

The others are for unusual setups. The defaults assume you run npd as the user that owns
the apps.

| Setting | Default |
|---|---|
| `deploy_key_file` | `~/.ssh/npd_deploy` |
| `user` | the user running npd; the apps run as this |
| `unit_path` | `~/.local/bin:/usr/local/bin:/usr/bin:/bin`, the apps' `PATH` |
| `data_root` | `~/app-data`; each app's folder is `<data_root>/<app>` |
| `port_range_start`, `port_range_end` | `8200` and `8300`; the end isn't used |
| `build_timeout` | `600` seconds per build step |
| `systemctl` | `/usr/bin/systemctl` |
| `etc_env_dir` | `/etc/npd/env` |
| `etc_systemd_dir` | `/etc/npd/systemd` |
| `nginx_snippet_dir` | `/etc/nginx/npd.d` |
| `static_dir` | `/var/www/npd` |
| `command` | `~/.local/bin/npd`, which the backup timer runs |
| `etc_backup_unit_dir` | `/etc/npd/systemd/backup` |
| `backup_env_file` | `/etc/npd/backup.env` |
| `backup_state_dir` | `~/.local/state/npd/backup` |
| `backup_warn_after_hours` | `48` |

An unknown name in the file is an error. An environment variable called `NPD_` and the name
in capitals, such as `NPD_SITE_URL`, wins over the file. A variable set in your shell doesn't
reach a deploy on push or the backup timers, so use the file for anything they need.
