# App data folders and backups — design

November 2026. Written before the move from the old natpat.net droplet
(Ubuntu 20.04) to a fresh Ubuntu 24.04 server.

## Why

A sweep of natpat.net found every app keeping its data somewhere different:
pokemon and crochet inside their git clones (`server/collection.db`,
`server/crochet.db`), coach and cronometer under `~/app-data/<app>/`, the blog
at `/blog` at the top of the disk. Nothing is backed up off the box. The only
copies are a few hand-made `*.bak.db` files and old blog folders on the same
disk. All irreplaceable data together is about 250 MB.

The owner wants two things before moving servers:

1. **A data folder as a first-class npd idea.** Each app is given one folder
   for its data, so "where does this app keep things" has one answer.
2. **Backups that npd sets up and keeps running**, going off the box, so that
   rebuilding a server is: set up backups, install the apps, restore their
   data.

## Goals

- Every app gets a data folder, `~/app-data/<app>/` by default, created by
  npd and passed to the app as `NPD_DATA_DIR`.
- An app declares in `npd.toml` exactly what to back up and how. Nothing is
  inferred from file names or locations.
- Backups run on a schedule npd generates and manages, per app, with no
  hand-written cron jobs or timers.
- Backups leave the box, encrypted, to a destination configured once per
  server. Cloudflare R2 is the intended destination on natpat.net, but nothing
  in npd is specific to R2 or to that server.
- Restoring an app is one command that never destroys what it replaces.
- A backup that stops working is noticed, by npd's own status and deploys,
  and (optionally) by an outside service that emails when backups go quiet.

## Non-goals

- Forcing apps to keep data in the data folder. npd provides it; apps may
  still write elsewhere (the blog keeps `/blog` until it is moved).
- Backing up anything npd can regenerate or re-fetch: clones, built output,
  virtualenvs, `node_modules`, generated units and nginx snippets, TLS
  certificates.
- Whole-server backups or images.
- Backing up the server's hand-made configuration (nginx `sites-available`,
  firewall, SSH keys). That is part of the migration, not this feature.

## Anti-goals (would make this a failure even if it works)

- **Setup that only works if someone remembers a manual step.** Config is
  plain files the owner may edit or copy between servers (owner's
  clarification); `npd backup setup` is a helper that fills them in, not the
  only way.
- **npd ballooning.** npd makes consistent copies of declared data and drives
  an established backup tool. It does not implement encryption,
  deduplication, retention or storage protocols itself.
- **Coupling to one server or one provider.** Everything box-specific comes
  from `npd backup setup` or `settings.py`, never hardcoded.
- **Magic coupling between apps and npd.** An app only ever sees one
  environment variable. How an app's files are copied is stated in its
  `npd.toml`, not guessed.

## Constraints (from npd's CLAUDE.md)

- Dependencies: the owner has relaxed "standard library only" to "small
  dependencies when the benefit clearly outweighs having one" (CLAUDE.md to be
  updated when one is first added). This design needs none: SQLite's backup
  API and HTTP requests are in the standard library, and restic is an external
  program, run as a subprocess through the `Runner` seam unless its output is
  for a human to watch live.
- State: the owner's intent behind "no state file" is **no state that cannot
  reasonably be recovered from somewhere else**. Small records are fine when
  losing them costs nothing that cannot be rebuilt.
- Every generated file carries the managed header; foreign files are never
  overwritten.
- `sudo` is only ever `systemctl` and `nginx`.
- Never delete app data. Only `remove --purge`, after confirmation, deletes it.
- Apply is all-or-nothing, across every artifact kind.
- Unchanged apps should render byte-identically. **This feature breaks that
  once:** adding `NPD_DATA_DIR` to every unit restarts every app at its next
  update. That is accepted, and should be called out in the commit and README.
- Tests first; `uv run pytest`.

## The design

### 1. The data folder

- Every app gets `NPD_DATA_DIR` in its environment (service unit, and the
  environment `npd dev` builds). In production it is
  `<data root>/<app>`, where the data root defaults to `~/app-data` and can
  be changed with the `NPD_DATA_ROOT` environment variable, the same way
  `NPD_STATIC_DIR` and the other `NPD_*` locations work (they are read in
  `settings.py`; nobody edits that file).
- npd creates the folder on install and update if it is missing (mode 0700,
  owned by the service user), and never deletes it, except under
  `remove --purge`, which already asks before deleting app data and should
  now list this folder too.
- `npd dev` sets `NPD_DATA_DIR` to a gitignored folder inside the checkout
  (builder's call on the name, e.g. `.npd-data/`), so local runs never touch
  real data.
- With `sandbox = true`, the data folder must be writable inside the sandbox
  (today only the clone is).
- `NPD_DATA_DIR` joins the reserved environment names, so an app cannot set
  it in `[env]`.

### 2. Declaring what to back up

A new optional `[backup]` table. Absent means "this app has nothing to back
up": no timer, no backup. Proposed shape:

```toml
[backup]
paths = ["$NPD_DATA_DIR"]              # files or folders, copied as they are
sqlite = ["$NPD_DATA_DIR/coach.db"]    # SQLite databases, copied with SQLite's
                                       # online backup so a live database is
                                       # never caught mid-write
```

- Both lists hold paths. `$NPD_DATA_DIR` is the only variable expanded.
- Every declared path must be readable and writable by the service user
  (backup, restore and the timer all run as that user; `sudo` stays limited to
  `systemctl` and `nginx`). `npd backup` and `npd restore` check this first
  and say which path and what owns it (my call). On natpat.net, `/blog` is
  already owned by the service user.
  Relative paths are relative to the clone (so pokemon can declare
  `server/collection.db` before it moves). Absolute paths are allowed (the
  blog's `/blog`).
- A path in `sqlite` may also sit inside a folder in `paths` (the common case,
  as in the example). The sqlite copy wins for that file, and its
  `-wal`/`-shm` files are left out of the plain copy. Because that overlap is
  easy to misread in the config, **npd shows it**: `npd backup <app>
  --dry-run` lists every file it would back up and how (owner asked for this
  to be clearer), e.g.

  ```
  ~/app-data/coach/
    coach.db                 safe SQLite copy
    coach.db-wal, -shm       skipped (included in coach.db's copy)
    coach-20261006.bak.db    plain copy
  ```

  The README's `[backup]` example carries a comment on this exact case.
- At least one of the two lists must be non-empty. Unknown keys are rejected,
  as for every table.
- npd does not check at parse time whether paths exist (the server parses
  the config before the app has ever run). `npd backup` fails clearly if a
  declared path is missing.

### 3. Where backups go: restic, configured once per server

npd hands storage to **restic**: a widely used, single-binary, open-source
backup tool. It encrypts before upload, only uploads changes, keeps a prunable
history, and speaks S3, which covers Cloudflare R2, Backblaze B2, AWS and
others. restic is installed from the distro or its release (Ubuntu 24.04
ships a current one); `npd backup setup` checks it is present and says how to
install it if not.

`npd backup setup` (run once per server, interactive) asks for:

- the **repository base**, e.g.
  `s3:https://<account>.r2.cloudflarestorage.com/natpat-backups`;
- the **storage credentials** (for S3-style storage, an access key id and
  secret);
- the **encryption password** (or generates one and tells the owner to save it
  in their password manager, since without it the backups are unreadable,
  including by the owner);
- optionally, a **success URL template** containing `{app}` (see section 6).

It stores them the way npd stores app secrets: one `0600` env file under
`/etc/npd/` (builder's call on the name, e.g. `/etc/npd/backup.env`). Running
it again shows what is set and lets each value be changed.

**Each app has its own restic repository**: `<repository base>/<app>`. So
pruning, restoring or a stuck lock on one app never touches another, and two
apps' backups can run at the same time. All repositories share the one
encryption password.

### 4. Taking a backup: `npd backup <app>`

Runs by hand at any time (e.g. before a risky migration), and is what the
timer runs. For one app it:

1. Reads `[backup]`. With no `[backup]`, says so and exits successfully.
2. Copies each `sqlite` database with SQLite's online backup API (Python's
   `sqlite3.Connection.backup`) into a staging folder.
3. Runs `restic backup` over the `paths` and the staged sqlite copies.
4. Applies retention with `restic forget --prune`. Default: keep 7 daily,
   4 weekly, 12 monthly (my call; overridable in `settings.py`).
5. If a success URL template is configured, requests it with this app's
   name substituted (failure to reach it is a warning, not a failed backup).
6. Removes the staging folder.

**Requirement for the builder:** a restore must put every file back at its
original path, including the sqlite files that were backed up from a staging
copy. One way is to record a small manifest in each snapshot mapping staged
paths to original paths, or to lay the staging folder out so the original
paths can be recovered. How is the builder's call, but it must be tested
end-to-end against a real (local) restic repository.

Backups do not take npd's deploy lock (a first upload of the blog's 230 MB
should not hold up deploys). Restore does take it.

### 5. The schedule: one timer per app, generated by npd

- For each app with `[backup]`, npd renders a oneshot service and a timer as
  generated, managed-header files. They live alongside the app's unit and are
  linked and enabled the same way. They are new artifact kinds in
  `paths.ARTIFACT_KINDS`, so they get the same all-or-nothing apply, diff and
  foreign-file protection as everything else.
- The service runs `npd backup <app>` as the service user, at low CPU and IO
  priority.
- The timer fires daily at a time spread across the night per app (derived
  deterministically from the app name, so it renders identically every time),
  with `Persistent=true` so a run missed while the box was down happens at
  next boot.
- Adding `[backup]` creates the timer at the next update. Removing it removes
  the timer. `npd remove` removes it too.
- No per-app schedule setting for now (my call). Daily is the only schedule.

### 6. Knowing when backups stop working

Three layers, from what is visible locally to what reaches the owner while
they are not looking:

- **`npd list`** gains a backup column per app: time since the last
  successful backup, or `FAILED` with when. Apps without `[backup]` show `-`.
- **Where that comes from (my call):** a small status file per app, written
  by `npd backup` at the end of every run, success or failure, whether started
  by the timer or by hand: the time of the last run, its result, the time of
  the last success, and the error if it failed. It lives outside the data
  folder (e.g. under `~/.local/state/npd/backup/<app>.json`; location
  overridable like the other `NPD_*` paths) so it is never itself backed up
  or restored. Not systemd's in-memory record of a unit's last run, which a
  reboot wipes and which misses runs by hand; not restic, which would put a
  network call with credentials into every `npd list` and deploy. If the file
  is lost, the last successful backup can be recovered from `npd backup list`,
  which fits the owner's rule on state.
- **Deploys warn, never fail, on backup health (owner's decision).** When
  `npd update` deploys an app with `[backup]` whose most recent backup run
  failed, or whose last successful backup is more than 2 days old (my call on
  the number; overridable in `settings.py`), the deploy goes ahead and prints a
  warning saying to run `npd backup <app>` to see the error. When run from
  the deploy hook the warning is formatted as a GitHub Actions `::warning::`
  annotation, so it shows on the run page. An app that has never been backed
  up gets the same warning. Backup health must never block a deploy: an
  expired storage key should not stop an urgent fix to an unrelated app.
- **An optional success URL, per app (owner's decision)** (set in
  `npd backup setup` as a template containing `{app}`, e.g.
  `https://hc-ping.com/<ping key>/{app}?create=1`): after each successful
  backup npd substitutes the app name and requests it. One URL per app means
  one broken app is noticed even while the others keep succeeding; a single
  server-wide URL would hide that. Services such as healthchecks.io (free at
  this scale, and able to create a check per app on its first ping) email the
  owner when an app's requests stop arriving, which is also the only layer
  that catches a dead server or timers that stopped. npd knows nothing about
  any particular service; it substitutes `{app}` and requests a URL, and
  setup rejects a template without `{app}`. How long backups may be missing
  before an email goes out (the owner wants "a few days", not one missed
  night) is configured on that service, not in npd.

### 7. Restoring

- **`npd backup list <app>`** shows the app's snapshots with dates.
- **`npd restore <app> [<snapshot>]`** restores the latest snapshot, or the
  named one:
  1. Shows exactly what will be replaced: each file's current size and date
     against the snapshot's. Asks for confirmation (no confirmation possible
     without a terminal, so it cannot run from the deploy hook).
  2. Stops the app's service.
  3. Moves aside, never deleting, **everything currently at the declared
     paths**: for a declared folder, its whole current contents, including
     files the snapshot does not have; for a declared sqlite database, also
     its `-wal` and `-shm` files, which SQLite would otherwise replay onto the
     restored, older database and corrupt it. They go into a dated folder
     under the data root that mirrors their original paths
     (e.g. `~/app-data/coach.before-restore-2026-11-08T0930/…`), never next
     to the data, since a declared path like `/blog` has a root-owned parent
     (my call). npd says where they went.
  4. Puts the snapshot's files at their original paths, so each declared
     path ends up exactly as it was in the snapshot (my call: exact, not
     laid over the current files; nothing is lost because step 3 kept it).
     Original paths are those **recorded in the snapshot**. If the app's
     current `[backup]` declares different paths (e.g. after its data moved
     into the data folder), restore says so, lists both, and asks before
     restoring to the recorded paths; `--to` is the way to restore old data
     and move it by hand (my call).
  5. Starts the service and runs the health check, as a deploy does.
- **`npd restore <app> --to <folder>`** restores into a separate folder
  without stopping or touching the app, for looking at old data or fishing
  out one thing.
- **On a fresh server**, `npd install` of an app that has `[backup]`, when
  the app's repository already has snapshots and its declared paths do not
  exist yet, prints a hint: backups exist, run `npd restore <app>`. It never
  restores on its own.

### Intended flow on a new server

```
npd backup setup                 # once: destination, credentials, password
npd install coach                # clone, build, start; hints that backups exist
npd restore coach                # bring the data back, after confirmation
```

## Left to the builder

- Exact command and flag names beyond those above, and their help text.
- The staging and manifest mechanism for restoring to original paths
  (section 4), within the stated requirement.
- File names for the backup env file and the timer/service units.
- How the deterministic nightly time is derived.
- Whether `npd backup` streams restic's output (a human may run it by hand)
  or captures it (the timer's journal records it either way). Follow the
  CLAUDE.md rule: output a human reads streams.

## Out of scope, for later

- Moving pokemon, crochet and the blog into their data folders. That is per
  app work, done as each one is touched, with the data copied across and its
  `[backup]` paths updated.
- The fiction data in `~/app-data/fiction` (no app installed) and the old
  wedding site: the owner decides whether to archive or keep them.
- A hard memory cap for build steps on cgroup v2 (already in the backlog).
