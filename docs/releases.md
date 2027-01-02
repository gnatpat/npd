# Releases

npd builds each version of an app in a folder of its own, switches to it, and goes back if
it doesn't start. This document explains what happens in a deploy, which user does each
part, and what that does and doesn't protect.

## Steps

1. **Check the request.** The repository must be under `allowed_repos` and the commit on
   its default branch. A push can't replace a newer commit, and an app's name can't be
   taken by another repository
2. **Build**, as the app's build user, while the old version keeps running
3. **Switch** the `current` link and nginx to the new release, and restart the app, which is
   down for a moment
4. **Check its health.** If it doesn't answer, npd starts the previous release again and the
   deploy fails. A first release has nothing to go back to, so it is left running for you to
   look at
5. **Tidy up**, keeping this release and the previous one

A deploy carries on if the connection that started it drops. If the server itself stops in
the middle of a switch, `npd list` says so, and the next deploy finishes or undoes it first.

## Going back

```console
$ npd deploy garden 3abb3c25
```

This uses the release that was kept, and builds it again if it has gone. Later pushes still
deploy, but a delayed push of an older commit is refused.

Going back restores the code, `[env]` and nginx config. It doesn't undo changes to the
database or to secrets, so an app should still work with a database that the next version
has changed. For example, add a column in one deploy and stop using the old one in a later
one.

If the default branch's history has been rewritten, npd can't tell which commit is newer and
refuses pushes until you run `npd deploy <app>` once.

## Folders

```
/srv/npd/apps/garden/
  current -> releases/a3f91c2e07bd
  secrets
  releases/a3f91c2e07bd/
    code/         the repository at that commit, and what its build made
    npd.toml      npd's own copy
    settings      [env], PORT and NPD_COMMIT
    start         the start command
  unfinished      only during a switch
```

npd reads the live commit and port from there, and keeps no other record of them.

## Users

| What | Runs as | Can write to |
|---|---|---|
| build steps, a secret's `command` | `npdb-garden` | the new release's `code/` and a download cache |
| the app, `npd run`, `after_install` | `npd-garden` | the app's data |
| copying data for a backup, and putting it back | `npd-garden` | the app's data |
| fetching code, writing settings and nginx files, sending backups | `npd` | npd's own folders |

So an app can't read another app's data or secrets, or change its own code. A build can't
read the app's data, or change a release that is already built.

`npd` reaches root only through `/usr/local/sbin/npd-root`, a short script that starts and
stops npd's own services and reloads nginx. Your laptop's key is locked to `npd-server`, and
GitHub's to naming a repository and a commit.

### Limits of this

- **A stolen GitHub key** can deploy any commit on the default branch of any of your
  repositories that has an `npd.toml`, including one whose checks failed
- **nginx** starts as root and reads files that `npd` writes, so someone who took over the
  `npd` user might still find a way to root
- **The network** is open: an app can reach the internet and other apps' local ports
- **Disk space** is shared, and one app can fill it. npd refuses to build with less than 1 GB
  free, but doesn't limit what an app stores
- **Your own login** on the server can use `sudo`, so its keys need as much care as before
