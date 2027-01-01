# Backlog

Rough, unordered-within-sections. Found while migrating natpat.net onto npd
(September 2026).

## Bugs

- **`npd dev --prefix` is ignored for static apps.** It serves the output
  directory at `/` regardless. Either route it through the prefix proxy like
  services, or refuse the flag.
- **Republishing the live commit briefly 404s.** `publish` `rmtree`s
  `<name>-<commit>` before copying, but when that commit is already live the
  symlink points straight at the directory being deleted. Copy to a temp
  directory and swap instead.
- **`npd dev` crashes when `.env` is a directory** (`IsADirectoryError`), which
  it is in any repo with an old virtualenv named `.env` (e.g. shogi). Treat a
  non-file `.env` as absent.
- **`npd diff` on an installed service always shows the `NPD_COMMIT` line as
  a pending removal**, because diff deliberately runs no git. Known and
  documented in `commands.diff`, but noisy; could read the stamped commit
  back from the existing unit instead.

## Improvements

- **Detect a relocated virtualenv.** Moving a clone breaks `.venv` (absolute
  shebangs) with a confusing `Failed to spawn: uvicorn`. Detect a venv whose
  paths don't match the clone and tell the user to `rm -rf .venv` (or do it).
- **Make `sandbox = true` work for uv apps.** The sandbox hides `/home`, and
  uv lives there: the binary (`~/.local/bin/uv`), its managed Pythons
  (`~/.local/share/uv/python`) and its cache (`~/.cache/uv`). Options to weigh:
  bind those read-only into the sandbox (the cache needs write access, or
  `UV_NO_CACHE`/a cache inside the clone); run `.venv/bin/<cmd>` directly
  instead of `uv run` so only the venv and its Python are needed; or install
  uv and Pythons system-wide (`/usr/local`, `UV_PYTHON_INSTALL_DIR`) so there
  is nothing in `/home` to expose. Check what each app writes besides its
  clone (pokemon's `collection.db` is in the clone, so that part is fine).
- **An app template on top of `npd init`.** The code apps share (password gate,
  MCP token check, page headers) is in https://github.com/gnatpat/natpat-kit. What
  each app goes on to edit (page, database, tools, tests, `api.js`) is still copied
  by hand. coach and fiction have yet to move to the kit.
- **`[dev.env]` overrides.** Blog's dev start is
  `env INSTANCE_PATH=$PWD/instance uv run flask ...` only because `[env]`
  can't differ between production and dev.
- **A streaming option for SSE apps.** Something like `nginx.streaming = true`
  that renders `proxy_buffering off;` and a longer `proxy_read_timeout` into
  the location (and makes `npd dev`'s proxy flush instead of buffering). Today
  every streaming app works around it itself: `exercise` (coach) sends
  `X-Accel-Buffering: no` and a 15 s SSE keepalive comment so nginx neither
  buffers the reply nor hits the default 60 s read timeout mid-turn
  (`src/coach/app.py`, `SSE_HEADERS` / `KEEPALIVE_SECONDS`). With the option,
  those become unnecessary (keep the keepalive anyway if any other proxy sits
  in front).
- **A hard memory cap for build steps on cgroup v2 boxes.** `build.run_step`
  lowers a step's priority, makes it the OOM killer's first pick and times it
  out, but cannot cap its memory: natpat.net (Ubuntu 20.04) is cgroup v1, where
  `systemd-run --user --scope -p MemoryMax=...` runs but is not enforced. On a
  cgroup v2 box with the memory controller delegated to the user manager
  (Ubuntu 22.04+), wrapping each step in that command would make a greedy
  build fail on its own instead of pushing the apps into swap. Detect support
  rather than assume it, since an unenforced limit looks like a working one.
- **Measured build memory (pokemon, November 2026):** `npm install` with
  packages already present ~100 MB, `tsc -b` ~390 MB, `vite build` ~215 MB.
  Type-checking is the heaviest step and not needed to produce the bundle;
  an app could run it in CI instead (a check, not a deploy step) and build
  with `vite build` alone.
- **Quieter npm builds.** Consider recommending `npm ci --no-audit --no-fund`
  in the README's examples.

## Direction

- **Other places to deploy to** (AWS, Kubernetes). Not planned. The interface would
  be the README's "What an app can rely on", with something else in the right-hand
  column. Don't build a second backend, or an interface for one, until there is a
  real one to build: an interface designed from one example takes its shape. Until
  then, keep new `npd.toml` keys about what the app needs, not what provides it.
  What is tied to this kind of server today:
  - `[nginx]` is named after its provider, and so is what is in it.
  - Building happens in a clone on the server. Kubernetes runs a container image
    built somewhere else, so build and run would have to become separate steps.
  - One copy of an app on one disk. SQLite needs that wherever it runs.
  - The port and the deployed commit are read back from the systemd unit.

## Around the box (not npd code)

- **Delete the leftovers of moving data out of the clones** (December 2026),
  once a few nightly backups have run: `server/collection.db` in pokemon's
  clone, `server/crochet.db` in crochet's, and `~/manual-backups/blog-*`. The
  apps use their data folders now; the blog stays in `/blog`, which its
  `[backup]` names.
- **Decide about `~/app-data/fiction` and the wedding site.** No app is
  installed for either; archive them or keep them, and back them up if kept.

- **`site`'s GitHub Action holds an unrestricted SSH key** (probably the
  unlabelled one in `authorized_keys`), and its push hook runs `site.py`, so
  that secret is effectively root. Remove the key once `site` deploys through
  npd; until then consider deleting it and deploying `site` by hand. Also check
  whether the `DESKTOP-HJOM6N9` and `bethany@Nathans-MacBook-Pro.local` keys
  are still needed.
- **Blog: consider moving the route to `/blog/`** to match the other apps.
- **Move the main site generator (`gnatpat/site`) onto npd.** Today it deploys
  via GitHub Actions → push to `/site.git` → `post-receive` → `deploy.sh`, and
  rebuilds non-atomically by `rmtree`-ing `/public_html/www`. Needed:
  - npd: done — `nginx.path = "/"` is supported. The migration still has to
    delete the hand-written `location /` (and `@manual`) from
    `sites-available/natpat.net` in the same window, since nginx refuses two
    `location /` blocks. `error_page 404 /404/` can stay.
  - site: get the 68 MB of Unity games (`/resources/unity-games`) and `/static`
    (swfs, favicon) into the repo, or accept them as hand-managed inputs.
  - site: replace `requirements.txt` + `/env` with
    `uv run --with jinja2 --with pyyaml python site.py`.
- **Upgrade the droplet off Ubuntu 20.04** (standard support ended April 2025).
  Shogi runs on `python2.7`, which newer releases drop, so port it to Python 3
  as part of that (it has tests: `shogi_test.py`, `shogi_server_test.py`).
- **Delete the `build-deploy-tool` branch.**
