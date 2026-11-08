# App Data Folders and Backups Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give every npd app a data folder (`NPD_DATA_DIR`), and let an app declare `[backup]` so npd backs it up nightly to restic, restores it safely, and reports backup health.

**Architecture:** Config parsing stays pure (`config.py`); a new pure module decides which files a backup covers (`backup_plan.py`); a thin restic wrapper (`restic.py`) and the backup/restore commands (`backup.py`) run through the existing `Runner` seam. Per-app timers are two new generated artifact kinds rendered by `render.py` and applied by `reconcile.py` like units and nginx snippets.

**Tech Stack:** Python ≥3.11 standard library (`sqlite3`, `urllib.request`, `zlib`, `json`), restic (external binary), systemd timers, pytest.

**Spec:** `docs/superpowers/specs/2026-11-08-data-and-backups-design.md` — read it first; this plan argues from it.

## Global Constraints

- No new Python dependencies (spec: "This design needs none").
- restic: target 0.16+ (Ubuntu 24.04's package) and use only commands and flags that also exist in 0.9.6 (the owner's laptop): `init`, `cat config`, `backup --tag --exclude`, `forget --prune --keep-*`, `snapshots --json`, `restore --target`. Nothing version-specific such as exit code 10 for a missing repository.
- Every subprocess goes through `Runner` except output a human watches live; restic is called through `Runner` (captured) and npd prints its summary.
- Every generated file starts with `MANAGED_HEADER`; foreign files are never overwritten.
- `sudo` only ever runs `systemctl` and `nginx`.
- Never delete app data. Restore moves aside; only `remove --purge` (after confirmation) deletes, and it never touches the off-box restic repositories.
- Box-specific values live in `settings.py` with `NPD_*` env overrides; `Paths.under(root)` must redirect every new location for tests.
- Unknown `npd.toml` keys are rejected: add new ones to `_KNOWN_KEYS`.
- Deploys only ever **warn** about backups, never fail.
- Default data root `~/app-data`; status file under `~/.local/state/npd/backup/<app>.json`; backup env file `/etc/npd/backup.env` (0600); retention 7 daily / 4 weekly / 12 monthly; warn when last success is older than 48 hours.
- Tests first; `uv run pytest` from the repo root must pass after every task. Commit after every task (`feat:`/`fix:`/`docs:` prefix, prose body, `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`). Do not push.

## Review Focus

1. **A declared path that does not exist** (first backup before the app ever ran, or a typo): `npd backup` fails naming the path, writes a failed status, and does not create a snapshot. → Task 4.
2. **A sqlite file declared in `sqlite` but also inside a declared folder, with live `-wal`/`-shm` next to it**: backup contains the safe copy and none of `-wal`/`-shm`; restore moves the current `-wal`/`-shm` aside. → Tasks 3 and 8.
3. **Restoring when the current `[backup]` declares different paths than the snapshot recorded** (data moved to the data folder since): restore lists both and asks; a "no" changes nothing. → Task 8.
4. **`backup.env` missing on a server** (backups never set up): `npd backup` fails with "run `npd backup setup`"; `npd list` and deploys still work and show the app as not backed up; `install` prints no restore hint and makes no network call. → Tasks 4, 5, 8.
5. **An app named `setup` or `list`** would collide with `npd backup setup` / `npd backup list`: config rejects those names with a reason. → Task 2.

---

### Task 1: The data folder (`NPD_DATA_DIR`)

**Files:**
- Modify: `src/npd/settings.py`, `src/npd/paths.py`, `src/npd/config.py` (`RESERVED_ENV_KEYS`), `src/npd/render.py`, `src/npd/commands.py` (`_deploy`, `remove`), `src/npd/dev.py` (`resolve_env`)
- Test: `tests/test_render_unit.py`, `tests/test_commands.py`, `tests/test_dev.py`, `tests/test_config.py`

**Interfaces:**
- Produces: `settings.DATA_ROOT: Path` (env `NPD_DATA_ROOT`, default `Path.home() / "app-data"`); `Paths.data: Path` field (`under(root)` → `root / "app-data"`); `Paths.data_dir(name: str) -> Path` (= `self.data / name`); `dev.DEV_DATA_DIR = ".npd-data"`.

- [ ] **Step 1: Write the failing tests**
  - `test_render_unit.py::test_every_unit_carries_its_data_dir`: rendered unit contains `Environment="NPD_DATA_DIR=<paths.data>/pokemon"` on the line directly after the `PORT` line. Update the existing exact-bytes unit fixtures to include that line.
  - `test_render_unit.py::test_a_sandboxed_unit_can_write_its_data_dir`: with `sandbox = true`, the unit contains `BindPaths=<paths.data>/pokemon` after `BindPaths=<clone>`.
  - `test_commands.py::test_deploy_creates_the_data_dir_owner_only`: after `install`, `paths.data_dir("pokemon")` is a directory with mode `0o700`; a second `update` with a file inside it leaves the file.
  - `test_commands.py::test_purge_lists_and_deletes_the_data_dir`: `remove(..., purge=True, confirm=...)` — the confirm text contains the data dir path; after confirming it is gone; with `confirm` returning False it remains.
  - `test_config.py::test_npd_data_dir_is_reserved`: `[env] NPD_DATA_DIR = "x"` raises `ConfigError` matching `NPD_DATA_DIR`.
  - `test_dev.py::test_dev_points_the_data_dir_inside_the_checkout`: `resolve_env(config, {}, port=1, repo=tmp_path)["NPD_DATA_DIR"] == str(tmp_path / ".npd-data")`.

- [ ] **Step 2: Run them to verify they fail**
  Run: `uv run pytest tests/test_render_unit.py tests/test_commands.py tests/test_dev.py tests/test_config.py -q`
  Expected: the new tests FAIL; `resolve_env` fails on the unexpected `repo` argument.

- [ ] **Step 3: Implement**
  Add the setting, `Paths.data` and `data_dir()`. Add `"NPD_DATA_DIR"` to `RESERVED_ENV_KEYS`. In `_UNIT_TEMPLATE` add `'Environment="NPD_DATA_DIR={data_dir}"\n'` after the `PORT` line, and `BindPaths={data_dir}\n` after `BindPaths={clone}` in `_SANDBOX_TEMPLATE`. In `_deploy`, before `_run_build`, `mkdir(mode=0o700, parents=True, exist_ok=True)` the data dir. Add it to `remove`'s purge `targets`. `resolve_env` gains a keyword `repo: Path` and sets `NPD_DATA_DIR` to `repo / DEV_DATA_DIR` (creating it); update `run_dev`'s call. Add `.npd-data/` to the README's `npd dev` notes (gitignore advice) in Task 9.

- [ ] **Step 4: Run the full suite**
  Run: `uv run pytest -q` — Expected: all pass.

- [ ] **Step 5: Commit** — `feat: give every app a data folder, passed as NPD_DATA_DIR` (body must say every service unit changes once, so each app restarts at its next update).

---

### Task 2: Parse `[backup]`

**Files:**
- Modify: `src/npd/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces: `@dataclass(frozen=True) class BackupConfig: paths: tuple[str, ...] = (); sqlite: tuple[str, ...] = ()`; `AppConfig.backup: BackupConfig | None` (default `None`); `RESERVED_APP_NAMES = ("setup", "list")`.

- [ ] **Step 1: Write the failing tests** (in `test_config.py`, building variants by `.replace()` on `SERVICE_TOML`)
  - `test_parses_a_backup_section`: `paths = ["$NPD_DATA_DIR"]`, `sqlite = ["$NPD_DATA_DIR/coach.db"]` → `config.backup == BackupConfig(paths=("$NPD_DATA_DIR",), sqlite=("$NPD_DATA_DIR/coach.db",))` (raw strings; expansion is Task 3).
  - `test_backup_is_none_when_absent`.
  - `test_backup_needs_something_to_back_up`: `[backup]` with both lists empty or absent → `ConfigError` matching `backup.paths or backup.sqlite`.
  - `test_backup_lists_must_be_lists_of_strings`: `paths = "x"` → `ConfigError` matching `backup.paths must be a list`.
  - `test_an_unknown_backup_key_is_rejected`: `path = []` → `ConfigError` matching `unknown key backup.path`.
  - `test_an_app_cannot_be_named_after_a_backup_subcommand`: `name = "setup"` and `name = "list"` → `ConfigError` whose message mentions `npd backup setup`.
  - `test_a_static_app_may_declare_backup` (allowed; builder's call per the builder check).

- [ ] **Step 2: Run them to verify they fail** — `uv run pytest tests/test_config.py -q`; Expected: FAIL.

- [ ] **Step 3: Implement `_parse_backup(raw: dict | None) -> BackupConfig | None`** following `_parse_check`'s style; add `"backup": ("paths", "sqlite")` to `_KNOWN_KEYS`; check `RESERVED_APP_NAMES` alongside `_validate_app_name`, with a message saying why (`npd backup setup` / `npd backup list` are commands).

- [ ] **Step 4: Run** `uv run pytest -q` — Expected: all pass.

- [ ] **Step 5: Commit** — `feat: [backup] declares what an app needs backed up`.

---

### Task 3: Decide what a backup covers (pure), and `--dry-run` listing

**Files:**
- Create: `src/npd/backup_plan.py`
- Test: `tests/test_backup_plan.py`

**Interfaces:**
- Consumes: `BackupConfig` (Task 2), `Paths.data_dir` (Task 1).
- Produces:
  - `resolve_path(raw: str, *, repo: Path, data_dir: Path) -> Path` — expands only `$NPD_DATA_DIR`; relative → `repo / raw`; result absolute.
  - `@dataclass(frozen=True) class BackupPlan: paths: tuple[Path, ...]; sqlite: tuple[Path, ...]; excluded: tuple[Path, ...]` — `excluded` = each sqlite file and its `-wal`/`-shm` siblings that lie inside a declared folder (the plain copy must skip them).
  - `plan_backup(config: BackupConfig, *, repo: Path, data_dir: Path) -> BackupPlan`
  - `check_access(plan: BackupPlan) -> list[str]` — one human-readable problem per path that is missing or not readable+writable by the current user (message names the path and its owner).
  - `describe(plan: BackupPlan) -> str` — the `--dry-run` listing.

- [ ] **Step 1: Write the failing tests**
  - `test_npd_data_dir_is_expanded_and_relative_paths_are_from_the_clone`.
  - `test_a_sqlite_file_inside_a_declared_folder_is_excluded_from_the_plain_copy_with_its_wal_and_shm`: excluded == `(db, db-wal, db-shm)` for `paths=["$NPD_DATA_DIR"]`, `sqlite=["$NPD_DATA_DIR/coach.db"]`.
  - `test_a_sqlite_file_outside_every_declared_folder_excludes_nothing`.
  - `test_missing_paths_are_reported_by_name` (Review Focus 1): `check_access` returns a message containing the missing path.
  - `test_dry_run_shows_how_each_file_is_copied`: with real files `coach.db`, `coach.db-wal`, `coach.db-shm`, `coach-20261006.bak.db` in the data dir, `describe(plan)` contains the lines `coach.db` + `safe SQLite copy`, `coach.db-wal, -shm` + `skipped (included in coach.db's copy)`, `coach-20261006.bak.db` + `plain copy` (spec section 2's example).

- [ ] **Step 2: Run them to verify they fail** — `uv run pytest tests/test_backup_plan.py -q`; Expected: FAIL (module missing).

- [ ] **Step 3: Implement** the functions above in `src/npd/backup_plan.py` (pure apart from `check_access`/`describe` reading the filesystem; no subprocesses).

- [ ] **Step 4: Run** `uv run pytest -q` — Expected: all pass.

- [ ] **Step 5: Commit** — `feat: work out which files a backup covers, and show it`.

---

### Task 4: `npd backup <app>`: snapshot, upload, prune, ping, status

**Files:**
- Create: `src/npd/restic.py`, `src/npd/backup.py`
- Modify: `src/npd/settings.py`, `src/npd/paths.py`, `src/npd/cli.py`
- Test: `tests/test_backup.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: Tasks 1–3.
- Produces:
  - settings: `BACKUP_ENV_FILE` (`NPD_BACKUP_ENV_FILE`, default `/etc/npd/backup.env`), `BACKUP_STATE_DIR` (`NPD_BACKUP_STATE_DIR`, default `~/.local/state/npd/backup`), `BACKUP_KEEP = {"daily": 7, "weekly": 4, "monthly": 12}`; `Paths.backup_env: Path`, `Paths.backup_state: Path` (both redirected by `under`).
  - `backup.env` keys: `NPD_BACKUP_REPOSITORY` (base), `RESTIC_PASSWORD`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, optional `NPD_BACKUP_SUCCESS_URL` (template containing `{app}`).
  - `restic.py`: `class BackupNotSetUp(Exception)`; `restic_env(app: str, paths: Paths) -> dict[str, str]` (raises `BackupNotSetUp` if the file or `NPD_BACKUP_REPOSITORY`/`RESTIC_PASSWORD` is missing; sets `RESTIC_REPOSITORY = f"{base}/{app}"`); `ensure_repository(env, *, runner) -> None` (`restic cat config`, on failure `restic init`); `snapshots(env, *, runner) -> list[dict]` (`restic snapshots --json`).
  - `backup.py`: `MANIFEST_NAME = "npd-backup-manifest.json"`; `run_backup(config: AppConfig, repo: Path, *, paths: Paths, runner: Runner, now: Callable[[], datetime], ping: Callable[[str], None]) -> int`; `write_status(app, paths, *, ok: bool, when: datetime, error: str | None)`; `read_status(app, paths) -> BackupStatus | None` where `BackupStatus(last_run: datetime, ok: bool, last_success: datetime | None, error: str | None)`.
  - CLI: `npd backup <app> [--dry-run]` (`setup` and `list` reserved for Tasks 7–8).

- [ ] **Step 1: Write the failing tests** (`RecordingRunner` for restic; real sqlite files in `tmp_path`)
  - `test_backup_stages_a_safe_sqlite_copy_and_a_manifest`: after `run_backup`, the `restic backup` call's argv includes the staging dir and each `plan.paths`, and an `--exclude` for each `plan.excluded`; while restic "runs" (inspect via a runner hook) the staging dir holds a readable copy of the db with the same rows and `npd-backup-manifest.json` = `{"version": 1, "app": ..., "paths": [...], "sqlite": [{"staged": "sqlite/0-coach.db", "original": "<abs>"}]}`; afterwards the staging dir is gone.
  - `test_backup_initialises_a_new_repository_once`: `cat config` fails → `restic init` runs; succeeds → no init.
  - `test_backup_prunes_with_the_retention_policy`: a `restic forget --prune --keep-daily 7 --keep-weekly 4 --keep-monthly 12` call follows the backup.
  - `test_a_successful_backup_writes_status_and_pings_the_app_url`: `ping` called with `NPD_BACKUP_SUCCESS_URL` where `{app}` is replaced by the app name; `read_status` → `ok=True`, `last_success == now()`.
  - `test_a_failed_ping_is_a_warning_not_a_failed_backup`: `ping` raises `OSError` → exit 0, status ok, stderr mentions the URL.
  - `test_a_failed_backup_keeps_the_last_success_and_records_the_error`: restic backup returns 1 → exit 1, status `ok=False`, `last_success` unchanged from the previous status, `error` contains restic's stderr.
  - `test_a_missing_path_fails_before_any_restic_call` (Review Focus 1).
  - `test_backup_without_backup_env_says_to_run_setup` (Review Focus 4): exit 1, stderr contains `npd backup setup`, status written as failed.
  - `test_backup_of_an_app_without_backup_says_so_and_succeeds`.
  - `test_dry_run_prints_the_plan_and_calls_nothing`.
  - `test_cli.py`: parser accepts `["backup", "pokemon"]`, `["backup", "pokemon", "--dry-run"]`.
  - `test_backup.py::test_round_trip_with_real_restic` — `@pytest.mark.skipif(shutil.which("restic") is None, ...)`: local repository in `tmp_path` (`NPD_BACKUP_REPOSITORY=<tmp>/repo`), real `RealRunner`; after `run_backup`, `restic snapshots --json` lists one snapshot. (Restore half added in Task 8.)

- [ ] **Step 2: Run them to verify they fail** — `uv run pytest tests/test_backup.py tests/test_cli.py -q`; Expected: FAIL.

- [ ] **Step 3: Implement**
  Order inside `run_backup`: plan (Task 3) → `check_access` → `restic_env` → stage (`sqlite3.connect(src).backup(sqlite3.connect(dst))`; staging dir `paths.backup_state / app / "staging"`, manifest written there) → `ensure_repository` → `restic backup --tag npd <staging> <paths...> --exclude <each excluded>` → `restic forget --prune <keep flags>` → ping (default `ping` = `urllib.request.urlopen(url, timeout=10)`) → `write_status` → remove staging (in a `finally`). Print restic's stdout summary after each call; on failure print its stderr. Status file `paths.backup_state / f"{app}.json"`, written atomically. Exit code 1 on any failure.

- [ ] **Step 4: Run** `uv run pytest -q` — Expected: all pass (the real-restic test skips if restic is absent; install it with `sudo apt install restic` to run it).

- [ ] **Step 5: Commit** — `feat: npd backup <app> sends a consistent copy of an app's data to restic`.

---

### Task 5: Backup health in `npd list` and deploy warnings

**Files:**
- Modify: `src/npd/settings.py`, `src/npd/commands.py` (`AppStatus`, `status_of`, `_deploy`), `src/npd/cli.py` (list printing), `src/npd/deploy_hook.py`
- Test: `tests/test_commands.py`, `tests/test_cli.py`, `tests/test_deploy_hook.py`

**Interfaces:**
- Consumes: `read_status` (Task 4), `AppConfig.backup` (Task 2).
- Produces: `settings.BACKUP_WARN_AFTER = timedelta(hours=48)` (`NPD_BACKUP_WARN_AFTER_HOURS`); `backup.health(config: AppConfig, paths: Paths, now: datetime) -> str | None` (warning text or `None`); `backup.describe_status(status: BackupStatus | None, now: datetime) -> str` (`"9h ago"`, `"FAILED 2d ago"`, `"never"`); `AppStatus.backup: str` (`"-"` when no `[backup]`); deploy hook sets `os.environ["NPD_ANNOTATE"] = "github"` before `cli.main`.

- [ ] **Step 1: Write the failing tests**
  - `test_health_is_quiet_after_a_recent_success`; `test_health_warns_when_the_last_run_failed`; `test_health_warns_when_the_last_success_is_older_than_48h`; `test_health_warns_when_never_backed_up`; each warning text contains `npd backup <app>`.
  - `test_a_deploy_with_unhealthy_backups_warns_and_still_succeeds`: `install` returns 0, stdout contains the warning.
  - `test_under_the_deploy_hook_the_warning_is_a_github_annotation`: with `NPD_ANNOTATE=github` the line starts `::warning title=npd backup::`.
  - `test_list_shows_backup_age_or_dash`: `status_of(...).backup` is `"-"` without `[backup]`, `"never"` before any run, `"9h ago"` for a status 9 hours old; list output has a backup column.
  - `test_deploy_hook.py::test_deploy_hook_asks_for_github_annotations`.

- [ ] **Step 2: Run them to verify they fail** — `uv run pytest tests/test_commands.py tests/test_cli.py tests/test_deploy_hook.py -q`; Expected: FAIL.

- [ ] **Step 3: Implement** `health` and `describe_status` in `backup.py`; call `health` at the end of `_deploy` (after the health check, for services and static apps alike) and print the result; add the column in `cli.py`'s list printing; set the env var in `deploy_hook.main`.

- [ ] **Step 4: Run** `uv run pytest -q` — Expected: all pass.

- [ ] **Step 5: Commit** — `feat: show backup health in npd list and warn about it on deploy`.

---

### Task 6: Nightly timers as generated artifacts

**Files:**
- Modify: `src/npd/settings.py`, `src/npd/paths.py`, `src/npd/render.py`, `src/npd/reconcile.py`, `src/npd/commands.py` (`_deploy`, `remove`, `installed_apps`)
- Test: `tests/test_render_unit.py` (or new `tests/test_render_backup.py`), `tests/test_reconcile.py`, `tests/test_commands.py`, `tests/test_ports.py`

**Interfaces:**
- Consumes: `AppConfig.backup`.
- Produces:
  - `settings.NPD_COMMAND` (`NPD_COMMAND`, default `~/.local/bin/npd`); `settings.ETC_BACKUP_UNIT_DIR` (default `ETC_SYSTEMD_DIR / "backup"`); `Paths.backup_units: Path`.
  - `ArtifactKind` gains `prefix: str = ""`, and `file()` returns `directory / f"{prefix}{app}{suffix}"`. New kinds `BACKUP_SERVICE = ArtifactKind("backup service", ".service", "backup_units", prefix="npd-backup-")` and `BACKUP_TIMER = ArtifactKind("backup timer", ".timer", "backup_units", prefix="npd-backup-")`, both appended to `ARTIFACT_KINDS`. They live in a subfolder **and** carry a prefix: app discovery and port discovery glob `units/*.service`, so a backup unit there would appear as an app.
  - `render_backup_service(config, paths) -> str`, `render_backup_timer(config) -> str`, `backup_time(name: str) -> str` (`"HH:MM"`), included by `render()` when `config.backup` is set.

- [ ] **Step 1: Write the failing tests**
  - `test_backup_service_renders_exactly`: header; `Type=oneshot`; `User=<SERVICE_USER>`; `Environment="PATH=<UNIT_PATH>"`; `ExecStart=<NPD_COMMAND> backup <app>`; `Nice=19`; `IOSchedulingClass=idle`; no `[Install]`.
  - `test_backup_timer_renders_exactly`: header; `OnCalendar=*-*-* <backup_time(app)>:00`; `Persistent=true`; `Unit=npd-backup-<app>.service`; `[Install] WantedBy=timers.target`.
  - `test_backup_time_is_stable_and_spread_over_the_night`: same name → same time; times fall in 01:00–05:59 (`zlib.crc32(name.encode()) % 300` minutes after 01:00); two different sample names give different times.
  - `test_an_app_without_backup_renders_no_timer` and `test_an_app_without_backup_renders_byte_identically_to_before` (compare to the Task 1 fixture).
  - `test_reconcile.py::test_writing_a_backup_unit_triggers_daemon_reload` (classify by kind: any of `SYSTEMD_UNIT`, `BACKUP_SERVICE`, `BACKUP_TIMER`).
  - `test_commands.py::test_deploy_links_and_enables_the_backup_timer`: runner ran `systemctl link <service file>`, `systemctl link <timer file>`, `systemctl enable --now npd-backup-<app>.timer`.
  - `test_dropping_backup_disables_the_timer_and_removes_its_files`: `systemctl disable --now npd-backup-<app>.timer` runs before the files are removed.
  - `test_remove_disables_the_backup_timer`.
  - `test_backup_units_are_not_mistaken_for_apps`: `installed_apps` and `ports_in_use` ignore them.

- [ ] **Step 2: Run them to verify they fail** — `uv run pytest -q`; Expected: the new tests FAIL.

- [ ] **Step 3: Implement** as specified in Interfaces; in `_deploy`, after `apply_changes`, link/enable when the app has `[backup]`, or `disable --now` when it does not but a timer file was among the removals (do the disable *before* `apply_changes` removes the file); same in `remove`.

- [ ] **Step 4: Run** `uv run pytest -q` — Expected: all pass. Then render a real pair to `/tmp` and, on a machine with systemd, `systemd-analyze verify` them.

- [ ] **Step 5: Commit** — `feat: a nightly systemd timer per app with [backup]`.

---

### Task 7: `npd backup setup`

**Files:**
- Modify: `src/npd/backup.py`, `src/npd/cli.py`
- Test: `tests/test_backup.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: `Paths.backup_env`, `secrets.read_env_file` / `write_env_file`.
- Produces: `setup(*, paths: Paths, prompt: Callable[[str, str], str], which: Callable[[str], str | None] = shutil.which) -> int`; CLI `npd backup setup` (takes the npd lock).

- [ ] **Step 1: Write the failing tests**
  - `test_setup_writes_backup_env_owner_only`: answers for repository, key id, secret, password, URL → file mode `0o600` with exactly the five keys of Task 4.
  - `test_setup_keeps_existing_values_on_empty_answers` and shows each current value masked (`****` + last 4) in the prompt text; the repository is shown in full.
  - `test_setup_generates_a_password_when_asked`: answering `generate` stores a ≥32-character random password and prints a line telling the owner to save it in their password manager.
  - `test_setup_rejects_a_success_url_without_app_placeholder`: re-prompts (or errors) with a message containing `{app}`; empty URL is allowed (optional).
  - `test_setup_says_how_to_install_restic_when_missing`: `which` returns None → message contains `apt install restic`, exit 1, nothing written.

- [ ] **Step 2: Run them to verify they fail** — `uv run pytest tests/test_backup.py tests/test_cli.py -q`; Expected: FAIL.

- [ ] **Step 3: Implement** `setup`; dispatch `npd backup setup` in `cli.py` (add to the locked commands).

- [ ] **Step 4: Run** `uv run pytest -q` — Expected: all pass.

- [ ] **Step 5: Commit** — `feat: npd backup setup fills in /etc/npd/backup.env`.

---

### Task 8: Listing and restoring backups

**Files:**
- Create: `src/npd/restore.py`
- Modify: `src/npd/cli.py`, `src/npd/commands.py` (`install` hint)
- Test: `tests/test_restore.py`, `tests/test_backup.py` (real-restic round trip), `tests/test_cli.py`, `tests/test_commands.py`

**Interfaces:**
- Consumes: `restic_env`, `snapshots`, `MANIFEST_NAME`, `plan_backup`, `Paths.data`.
- Produces:
  - `list_backups(app: str, *, paths, runner) -> int` — CLI `npd backup list <app>`: one line per snapshot, newest first: short id, local date-time, size if restic reports it.
  - `restore(config, repo, *, paths, runner, confirm, snapshot: str = "latest", to: Path | None = None, now) -> int` — CLI `npd restore <app> [<snapshot>] [--to <folder>]`; `restore` (without `--to`) takes the npd lock.
  - `restore_hint(config, *, paths, runner) -> str | None` — used by `install`.

- [ ] **Step 1: Write the failing tests** (build a fake restored tree in the runner hook for `restic restore … --target <tmp>`; it contains the manifest at an arbitrary depth, the declared folder, and the staged sqlite copy)
  - `test_restore_shows_what_changes_and_does_nothing_without_confirmation`: the confirm text lists each declared path with current vs snapshot file count, total size and newest modification time; answering no leaves every file and makes no `systemctl` call.
  - `test_restore_moves_everything_at_the_declared_paths_aside_then_places_the_snapshot`: after yes: `systemctl stop <app>` before any move; every current file at the declared folder (including one the snapshot lacks) is under `<paths.data>/<app>.before-restore-<YYYY-MM-DDTHHMM>/<absolute path without the leading />`; the declared folder now holds exactly the snapshot's files; `systemctl start <app>` and the health check run after; stdout names the before-restore folder.
  - `test_restore_moves_aside_the_live_wal_and_shm` (Review Focus 2): current `coach.db-wal`/`-shm` end up in the before-restore folder and do not exist next to the restored `coach.db`; the restored db has the snapshot's rows.
  - `test_restore_asks_again_when_the_snapshot_paths_differ_from_the_config` (Review Focus 3): manifest paths ≠ current `plan_backup` paths → the confirm text lists both sets; answering no changes nothing.
  - `test_restore_to_a_folder_touches_nothing_live`: `to=<dir>` → files under `<dir>/<absolute original path>`, sqlite copies at their original names, no `systemctl` call, no confirm.
  - `test_restore_needs_a_terminal`: when `confirm` is the non-interactive refusal, it exits 1 with a message (never from the deploy hook).
  - `test_list_backups_prints_newest_first`.
  - `test_install_hints_at_restore_when_backups_exist_and_data_is_missing`; `test_install_gives_no_hint_and_makes_no_restic_call_without_backup_env` (Review Focus 4).
  - Extend `test_round_trip_with_real_restic` (skip without restic): back up, change and add files, restore with confirm=yes → declared paths match the first state exactly; the changed and added files are in the before-restore folder.

- [ ] **Step 2: Run them to verify they fail** — `uv run pytest tests/test_restore.py tests/test_backup.py tests/test_cli.py tests/test_commands.py -q`; Expected: FAIL.

- [ ] **Step 3: Implement**
  Before anything else, run `check_access` (Task 3) on the declared paths' parent folders so a permission problem is reported up front, naming the path and its owner. Order inside `restore`: `restic restore <snapshot> --target <paths.data>/.<app>.restore-<ts>` (same filesystem as the data, so moves are renames) → locate the single `npd-backup-manifest.json` under it (error if none or several) → map each manifest path to its restored copy (`target / path.relative_to("/")`) → if `to`: lay out under `to` and stop → compare with `plan_backup` and build the confirm text → confirm → `systemctl stop` (services only) → move current contents and `-wal`/`-shm` aside → move restored files into place, copy staged sqlite files to their originals → remove the temporary restore folder → `systemctl start` → `wait_healthy` as `_deploy` does → print the before-restore folder. `restore_hint` returns text only when `[backup]` is set, `backup.env` exists, every declared path is missing, and `snapshots()` is non-empty.

- [ ] **Step 4: Run** `uv run pytest -q` — Expected: all pass.

- [ ] **Step 5: Commit** — `feat: npd restore puts an app's data back without destroying what it replaces`.

---

### Task 9: Documentation

**Files:**
- Modify: `README.md`, `CLAUDE.md`, `BACKLOG.md`

- [ ] **Step 1: README**: in the `npd.toml` example add `[backup]` with the comment from spec section 2 (sqlite inside a declared folder); new sections **Data folders** (what `NPD_DATA_DIR` is, `~/app-data/<app>`, `.npd-data/` in dev, add it to `.gitignore`, the one-time restart) and **Backups** (restic, `npd backup setup`, `/etc/npd/backup.env` may be edited or copied by hand, `npd backup <app> [--dry-run]`, `npd backup list`, `npd restore` and `--to`, the per-app success URL and that the "how late before emailing" setting lives on that service, the flow on a new server from spec section 7); add the new `NPD_*` variables to the Configuration table and the commands to the Commands block.
- [ ] **Step 2: CLAUDE.md**: reword "No state file" to the owner's rule (no state that cannot reasonably be recovered from elsewhere; name the backup status file as the example) and "Standard library only" to "small dependencies when the benefit clearly outweighs having one"; mention `ARTIFACT_KINDS` now has four kinds and backup units live in their own folder with a prefix.
- [ ] **Step 3: BACKLOG**: add "move pokemon, crochet and the blog into their data folders"; add "decide about `~/app-data/fiction` and the wedding site".
- [ ] **Step 4: Run** `uv run pytest -q` — Expected: all pass.
- [ ] **Step 5: Commit** — `docs: data folders and backups`.
