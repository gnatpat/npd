# Backups

An app with a `[backup]` table gets a nightly backup, encrypted and sent off the server.
npd makes consistent copies of the files it names, and [restic](https://restic.net) does
the encrypting, deduplicating and pruning. This document covers declaring and setting up
backups, noticing when they stop, and getting data back.

## Contents of a backup

```toml
[backup]
paths = ["$NPD_DATA_DIR"]                # files or folders, copied as they are
sqlite = ["$NPD_DATA_DIR/coach.db"]      # SQLite databases, copied while in use
```

A backup contains only what these two lists name, so not the clone, builds or secrets.
`npd backup <app> --dry-run` lists each file and how it would be copied.

Put every live database in `sqlite`. A plain copy of a database that is being written can
catch it half done, and `sqlite` uses SQLite's own online backup to avoid that. A database
can also be inside a folder in `paths`, in which case only the safe copy is kept.

- `$NPD_DATA_DIR` is the only variable filled in, and a relative path is from the clone
- Each path must exist, and be readable and writable by the user the app runs as
  - A backup that finds one missing fails and saves no snapshot
- An app can't be called `setup` or `list`, because those are `npd backup` commands

## Setup

Once per server, install restic (`sudo apt install restic`) and run `npd backup setup`.
It asks for:

- where to keep the backups, such as
  `s3:https://<account>.r2.cloudflarestorage.com/my-backups`
- the access key id and secret for that storage
- an encryption password, or `generate` to have one made and shown once
- a [success URL](#monitoring), which is optional

**Keep the encryption password in a password manager.** The backups can't be read without
it, and it can't be recovered from the server if the server is lost.

Running the command again shows what is set, with secrets masked, and an empty answer
keeps the current value. The values are in `/etc/npd/backup.env`, which you can edit, or
copy from another server:

```
NPD_BACKUP_REPOSITORY
AWS_ACCESS_KEY_ID
AWS_SECRET_ACCESS_KEY
RESTIC_PASSWORD
NPD_BACKUP_SUCCESS_URL      (optional)
```

npd ignores `RESTIC_*` and `AWS_*` variables from your shell. Each app gets its own restic
repository under its own name, so a stuck lock or a restore for one app doesn't affect
another.

## Schedule

Each app backs up at a time between 01:00 and 05:59, worked out from its name so that they
don't all start together. A backup missed while the server was off runs when it is next
on. Each runs at the lowest priority and is stopped after six hours. restic keeps 7 daily,
4 weekly and 12 monthly snapshots. These can't be changed per app.

`npd backup <app>` takes one straight away, for example before a risky change. It doesn't
hold up deploys, and stops if another backup of the same app is running.

The schedule is a systemd timer called `npd-backup-<app>.timer`, which npd manages with
the rest of the app's config. It runs `~/.local/bin/npd`. Set `command` in the
[settings](settings.md) if npd is somewhere else or the apps run as a different user.

## Monitoring

`npd list` shows how long ago each app last backed up, or `never` or `FAILED`. An app
without `[backup]` shows `-`.

A deploy prints a warning, and still succeeds, if the last backup failed or the last good
one is more than 48 hours old (`backup_warn_after_hours`). For a deploy on push the warning
appears on the GitHub run.

Both of those need the server to be up. To hear about a dead server, set a success URL,
which npd requests after each good backup:

```
https://hc-ping.com/<key>/{app}?create=1
```

A service such as healthchecks.io then emails you when the requests stop. npd replaces
`{app}` with the app's name and refuses a URL without it, because one shared URL would hide
a single app that had stopped. Set how late is too late in that service. A few days is
sensible.

## Restore

```console
$ npd backup list pokemon                  # snapshots, newest first
$ npd restore pokemon                      # the latest
$ npd restore pokemon 3f9a1c0e             # a named one
$ npd restore pokemon --to /tmp/old        # into another folder
```

`npd restore` shows what is on the server against what the snapshot would put there, and
asks you to type `yes`, so over SSH it needs `ssh -t`. It then stops the app, puts the
files back, starts the app and checks its health.

Everything at the named paths is first moved to `~/app-data/<app>.before-restore-<date>/`.
That includes files the snapshot doesn't have, so the paths end up as they were when it was
taken. If a restore stops partway, it says where the files are and leaves the app stopped.

`--to` doesn't stop or change the app, so use it to look at old data or take one file out.
It lays files out under their original paths, and won't overwrite what is already there.

- If `[backup]` has changed since the snapshot, files go to the paths recorded in the
  snapshot, and npd lists both and asks again
- npd refuses to restore while a backup of the same app is running
- npd refuses a snapshot of the whole data root, which would move every app's data, unless
  you use `--to`

### Undoing a restore

Undoing a restore loses what the app has written since, unless you keep the files from
step 2.

1. Stop the app with `sudo systemctl stop <app>`. A static app has nothing to stop.
2. Move the restored files out of the way. Leave a named folder itself in place, empty.
3. Move the contents of each folder under `<app>.before-restore-<date>/` back into the
   matching empty folder, and any single file back to its path. Skip
   `snapshot-plain-copies/` if it is there, because it was never live.
4. Start the app with `sudo systemctl start <app>`.

## New server

```console
$ npd backup setup        # or copy /etc/npd/backup.env from the old one
$ npd install coach       # says so if there are backups of it
$ npd restore coach
```

`npd install` asks for the app's secrets again, because they aren't in the backup.

## Removed apps

[Removing an app](../README.md#removal) takes one last backup and keeps the ones already
stored. Old snapshots are only thinned out when a new backup runs, so a removed app's stay
until you delete them from the storage yourself.
