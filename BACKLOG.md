# Backlog

Known bugs and ideas for npd itself, in no particular order within a section.

## Bugs

- **`npd dev --prefix` is ignored for static apps.** It serves the output
  directory at `/` regardless. Either route it through the prefix proxy like
  services, or refuse the flag.
- **`npd dev` crashes when `.env` is a directory** (`IsADirectoryError`), which
  it is in any repo with an old virtualenv named `.env` (e.g. shogi). Treat a
  non-file `.env` as absent.

## Improvements

- **An app template on top of `npd init`.** The code apps share (accounts,
  sign-in, chat connector, page headers) is in https://github.com/gnatpat/natpat-kit.
  What each app goes on to edit (page, database, tools, tests, `api.js`) is still copied
  by hand.
- **`[dev.env]` overrides.** Blog's dev start is
  `env INSTANCE_PATH=$PWD/instance uv run flask ...` only because `[env]`
  can't differ between production and dev.
- **A streaming option for SSE apps.** Something like `nginx.streaming = true`
  that renders `proxy_buffering off;` and a longer `proxy_read_timeout` into
  the location (and makes `npd dev`'s proxy flush instead of buffering). Today
  each streaming app has to work around it: send `X-Accel-Buffering: no`, and a
  keepalive comment every 15 s, so that nginx neither buffers the reply nor hits its
  60 s read timeout. With the option, those become unnecessary (keep the keepalive anyway if any other proxy sits
  in front).
- **Measured build memory (pokemon, November 2026):** `npm install` with
  packages already present ~100 MB, `tsc -b` ~390 MB, `vite build` ~215 MB.
  Type-checking is the heaviest step and not needed to produce the bundle;
  an app could run it in CI instead (a check, not a deploy step) and build
  with `vite build` alone.
- **Quieter npm builds.** Consider recommending `npm ci --no-audit --no-fund`
  in the README's examples.

- **Ask GitHub if a commit's checks passed.** A stolen deploy key can deploy a commit on
  the default branch whose checks failed.
- **Newer versions of the actions in `deploy.yml`.** GitHub warns on each run that
  `checkout@v4` and `setup-uv@v6` were made for Node.js 20.
- **A limit on each app's disk use**, such as a filesystem quota for its user.

## Direction

- **Other places to deploy to** (AWS, Kubernetes). Not planned. The interface would
  be the README's "App environment", with something else in the right-hand
  column. Don't build a second backend, or an interface for one, until there is a
  real one to build: an interface designed from one example takes its shape. Until
  then, keep new `npd.toml` keys about what the app needs, not what provides it.
  What is tied to this kind of server today:
  - `[nginx]` is named after its provider, and so is what is in it.
  - Building happens on the server, in the folder the app then runs from. Kubernetes runs
    a container image built somewhere else.
  - One copy of an app on one disk. SQLite needs that wherever it runs.
  - The port and the deployed commit are read back from the live release's folder.
