# Deploy on push

A push to an app's default branch can run its [checks](#checks) on GitHub, and then
`npd update <app>` on the server. This document covers setting that up for a server and
for an app, and what the checks do.

GitHub can't open a shell on the server. Its SSH key is locked to `npd-deploy`, which is
installed with npd and accepts one app's name. The server then pulls the app from its own
remote, so a leaked key can only redeploy what is already pushed. The server's host key is
pinned in the workflow, so a deploy doesn't trust a different machine that answers at that
address.

Deploys queue behind each other and behind commands you run by hand. A failed one shows up
as a failed run, with npd's output in the log.

## Server key

On your laptop, make the key and read the server's host key:

```console
$ ssh-keygen -t ed25519 -N "" -C npd-deploy -f ~/.ssh/npd_deploy
$ ssh <server> cat /etc/ssh/ssh_host_ed25519_key.pub
```

Put the host key in your laptop's [settings](settings.md), after the server's name:

```toml
host_key = "example.com ssh-ed25519 AAAA…"
```

On the server, add one line to `~/.ssh/authorized_keys`. It is the lock, followed by the
contents of `~/.ssh/npd_deploy.pub`:

```
command="/home/<user>/.local/bin/npd-deploy",restrict ssh-ed25519 AAAA… npd-deploy
```

## App workflow

`npd init` does this step for a new app or an existing one. To do it by hand, add
`.github/workflows/deploy.yml`:

```yaml
name: deploy
on: [push, workflow_dispatch]
jobs:
  deploy:
    uses: gnatpat/npd/.github/workflows/deploy.yml@main
    with:
      app: crochet
      server: <user>@example.com
      host_key: example.com ssh-ed25519 AAAA…
    secrets: inherit
```

and give the repository the private key:

```console
$ gh secret set NPD_DEPLOY_KEY -R <you>/<repo> < ~/.ssh/npd_deploy
```

Then run `npd install` on the server once. A push fails to deploy until the app is
installed, and again after it is [removed](../README.md#removal).

`workflow_dispatch` adds a "Run workflow" button for deploying again by hand. Pushes to
other branches show up as skipped runs.

A deploy has no terminal to ask for a secret at. Before pushing a new `[secrets]` entry
that has no `command`, run `npd secret set <app> <NAME>` on the server.

## Checks

```toml
[check]
workdir = "frontend"
steps = ["npm ci", "npx tsc -b"]
tools = { node = "24" }
```

The steps run in order and stop at the first failure, in which case the server isn't
contacted. `npd check` runs the same steps in your checkout.

GitHub's machine starts with none of your tools, and the workflow installs the ones that
`tools` names, at those versions: `node`, `python` or `uv`. A step that needs a tool you
didn't list fails with "command not found".

Put heavy work that isn't needed to produce the app here, because `[build]` runs on the
server alongside the other apps. For example, `vite build` doesn't need `tsc`, which can
use more memory than the bundling itself.
