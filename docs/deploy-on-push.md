# Deploy on push

A push to an app's default branch runs its [checks](#checks) on GitHub, and then deploys
that commit. This document covers setting that up for an app, and what the checks do.

GitHub sends the server a repository's address and a commit, and no code. Its SSH key is
locked to `npd-deploy`, which accepts only that request and fetches the commit itself. The
server's host key is pinned in the workflow, so a deploy doesn't trust a different machine
that answers at that address.

Deploys queue behind each other and behind commands you run by hand. A failed one shows up
as a failed run, with npd's output in the log. [Releases](releases.md) describes what
happens on the server.

## App workflow

The server's [setup](server.md#setup) makes the key. `npd init` does the rest for a new app
or an existing one. To do it by hand, add `.github/workflows/deploy.yml`:

```yaml
name: deploy
on: [push, workflow_dispatch]
jobs:
  deploy:
    uses: gnatpat/npd/.github/workflows/deploy.yml@main
    with:
      server: npd@example.com
      host_key: example.com ssh-ed25519 AAAA…
    secrets: inherit
```

and give the repository the private key:

```console
$ gh secret set NPD_DEPLOY_KEY -R <you>/<repo> < ~/.ssh/npd_deploy
```

`workflow_dispatch` adds a "Run workflow" button for deploying again by hand. Pushes to
other branches show up as skipped runs.

The first push puts the app online. If it declares a secret that you have to type, that
push fails and prints the `npd secret set` line to run for each one. Run the job again
afterwards.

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
