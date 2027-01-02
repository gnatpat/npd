# Settings

On your laptop, npd reads `~/.config/npd/config.toml`, which
[`npd setup-server`](server.md#setup) writes. The server has
[settings of its own](server.md#settings).

```toml
github_user = "me"
server = "npd@example.com"
host_key = "example.com ssh-ed25519 AAAA…"
```

| Setting | Meaning |
|---|---|
| `server` | Where `npd` sends the commands that are about the server |
| `github_user` | The account `npd init` makes repositories in |
| `host_key` | The server's host key, which `npd init` puts in each app's workflow |
| `deploy_key_file` | The key `npd init` gives to GitHub; `~/.ssh/npd_deploy` if left out |

Only `deploy_key_file` has a default. A command that needs a missing one says so, and an
unknown name in the file is an error. An environment variable called `NPD_` and the name in
capitals, such as `NPD_SERVER`, wins over the file. `NPD_CONFIG_FILE`
names another file, for a second server.
