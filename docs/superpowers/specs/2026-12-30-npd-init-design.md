# `npd init`: starting a new app

## Why

New apps were started by copying files from an existing one, so each began from
whichever app was picked, out of date in its own way. Five were started in
December 2026. `npd init garden` starts every app from npd's own files instead,
and does the GitHub setup that was a list of commands to remember.

## What it does

`npd init <name>` makes `<name>/` with `git init` and four files: `npd.toml`,
`.github/workflows/deploy.yml`, `.gitignore`, `CLAUDE.md`. `--static` gives the
static-site `npd.toml`. It then makes the private GitHub repo
`<NPD_GITHUB_USER>/<name>` and gives it the deploy key. `--no-github` skips that.

`npd init` with no name does the same inside an existing git repo: it adds only
the files that are missing and never overwrites one, and creates the GitHub repo
only if there is no `origin`. It is also how to retry a GitHub step that failed,
or do it later after `--no-github`. Outside a git repo it refuses.

- `gh`, its login, the key file and the repo name are checked before anything is
  created.
- It does not commit, push or install. A push would deploy an app that does not
  exist yet.
- The key goes to `gh` on stdin, never as an argument or in output.
- The files belong to the app from then on, so they do not carry the managed
  header. The deploy logic stays in npd's reusable workflow, which every app
  picks up without a change.
- Settings: `NPD_SERVER`, `NPD_HOST_KEY`, `NPD_DEPLOY_KEY_FILE`, beside the
  existing `NPD_GITHUB_USER`.

Not included: passwords, MCP and pages. Those are for a separate starter kit;
npd knows nothing about what is inside an app.

## Approaches

1. **`npd init`, making the folder, files and GitHub repo** (picked).
2. **`npd setup`, adding only the workflow and key to a finished repo.** Leaves
   `npd.toml` to be copied from another app, which is where the drift was.
3. **A GitHub template repo.** Nothing would test that its files still match what
   npd accepts, and it cannot set the key.
