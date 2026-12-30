"""Everything that is specific to one machine or one person, in one place.

Every value can be overridden with an environment variable. The defaults are
chosen so that running npd as the user who owns the apps needs no
configuration at all.

Known caveat: SERVICE_USER and the clone location (Paths.default(), under
Path.home()) must agree, because the generated unit's `User=` line runs the
app against a WorkingDirectory derived from that same home. Defaulting
SERVICE_USER to the invoking user keeps those consistent automatically. If
NPD_USER is set to a *different* user than the one running npd, the unit
will run as that user against clones cloned into the invoking user's home --
this module does not try to reconcile that, it is on whoever sets NPD_USER
to also make sure the clones live where that user expects them.
"""

import getpass
import os
from datetime import timedelta
from pathlib import Path

# The user the generated units run as, and whose home holds the clones.
# Defaults to whoever is running npd, which is almost always right and is
# what makes the tool work unmodified on someone else's machine.
SERVICE_USER = os.environ.get("NPD_USER") or getpass.getuser()

# The PATH the generated units use. Explicit rather than a login shell, so a
# unit never depends on a shell profile to locate `uv`.
UNIT_PATH = os.environ.get("NPD_UNIT_PATH") or f"{Path.home()}/.local/bin:/usr/local/bin:/usr/bin:/bin"

GITHUB_USER = os.environ.get("NPD_GITHUB_USER", "gnatpat")
# Where the server's nginx answers; $NPD_PUBLIC_URL is this plus the app's path.
SITE_URL = os.environ.get("NPD_SITE_URL") or "https://natpat.net"
# For `npd init`, on a laptop: where a pushed app deploys to, the server's host key
# (public, pinned in each app's workflow), and the private key locked to
# npd-deploy that GitHub is given.
SERVER = os.environ.get("NPD_SERVER") or "nathan@natpat.net"
HOST_KEY = os.environ.get("NPD_HOST_KEY") or (
    "natpat.net ssh-ed25519 "
    "AAAAC3NzaC1lZDI1NTE5AAAAICceDEju5ZpJJptHYCPzzBsTWmb9UczxmBqGpQfQMHL8"
)
DEPLOY_KEY_FILE = Path(
    os.environ.get("NPD_DEPLOY_KEY_FILE") or Path.home() / ".ssh/npd_deploy"
)
SYSTEMCTL = os.environ.get("NPD_SYSTEMCTL", "/usr/bin/systemctl")
PORT_RANGE_START = int(os.environ.get("NPD_PORT_RANGE_START", "8200"))
PORT_RANGE_END = int(os.environ.get("NPD_PORT_RANGE_END", "8300"))  # exclusive

# The on-disk layout. Paths.default() and Paths.under() (paths.py) are the
# only things that read these; a temp-directory root passed via --root or a
# test never touches these at all.
ETC_ENV_DIR = Path(os.environ.get("NPD_ETC_ENV_DIR", "/etc/npd/env"))
ETC_SYSTEMD_DIR = Path(os.environ.get("NPD_ETC_SYSTEMD_DIR", "/etc/npd/systemd"))
NGINX_SNIPPET_DIR = Path(os.environ.get("NPD_NGINX_SNIPPET_DIR", "/etc/nginx/npd.d"))
STATIC_DIR = Path(os.environ.get("NPD_STATIC_DIR", "/var/www/npd"))
# The command the nightly backup service runs (`<NPD_COMMAND> backup <app>`).
NPD_COMMAND = os.environ.get("NPD_COMMAND") or str(Path.home() / ".local/bin/npd")
# Backup units get their own folder: app discovery and port allocation glob
# ETC_SYSTEMD_DIR/*.service and must never see them.
ETC_BACKUP_UNIT_DIR = Path(
    os.environ.get("NPD_ETC_BACKUP_UNIT_DIR") or ETC_SYSTEMD_DIR / "backup"
)
# Where each app's data folder lives (<DATA_ROOT>/<app>), handed to the app as
# NPD_DATA_DIR. Outside the clone so a re-clone never takes data with it.
DATA_ROOT = Path(os.environ.get("NPD_DATA_ROOT") or Path.home() / "app-data")

# How long one build step may run, in seconds, before it is killed and the
# deploy fails. Generous for a normal build (a frontend takes seconds); its job
# is to end a build that has pushed a small box into thrashing, which otherwise
# never finishes and keeps the box unusable until someone kills it by hand.
BUILD_TIMEOUT = float(os.environ.get("NPD_BUILD_TIMEOUT", "600"))

# Backups (`npd backup`). The env file holds restic's repository base, its
# password and the storage keys, written once per server by `npd backup setup`.
BACKUP_ENV_FILE = Path(os.environ.get("NPD_BACKUP_ENV_FILE", "/etc/npd/backup.env"))
# Per-app status files (<app>.json) and the staging folder for sqlite copies.
# Outside every data folder, so a status file is never itself backed up or
# restored over.
BACKUP_STATE_DIR = Path(
    os.environ.get("NPD_BACKUP_STATE_DIR") or Path.home() / ".local/state/npd/backup"
)
# Retention, applied with `restic forget --prune` after every backup.
BACKUP_KEEP = {"daily": 7, "weekly": 4, "monthly": 12}
# `npd list` and deploys warn when an app's last successful backup is older
# than this (the timer runs nightly, so 48 hours is two missed nights).
BACKUP_WARN_AFTER = timedelta(hours=float(os.environ.get("NPD_BACKUP_WARN_AFTER_HOURS", "48")))
