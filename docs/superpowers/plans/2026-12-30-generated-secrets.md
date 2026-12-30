# Generated Secrets Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a `[secrets]` entry name a command that makes its value, and print the finished link when the value is set and on `npd secret show <app>`.

**Architecture:** `config.py` parses each secret into a `SecretConfig` (pure). `secrets.py` turns a secret and its value into the line to print. `commands.py` runs the command during `_collect_secrets`, prints fresh values at the end of `_deploy` and in `set_secret`, and gains `show_secrets`. `render.py` is untouched.

**Tech Stack:** Python ≥3.11 standard library, pytest.

**Spec:** `docs/superpowers/specs/2026-12-30-generated-secrets-design.md`

## Global Constraints

- No new dependencies. The command runs through `Runner` (npd reads its output).
- Generated units stay byte-identical.
- Only `npd secret show` prints a value when stdout is not a terminal.
- No error message includes a command's stdout, which may hold the value.
- A command failure stores nothing, not even prompted values from the same run.
- Tests first; `uv run pytest` passes after each task. Do not push. Commit only when the user asks.

## Review Focus

1. The named command is not installed on the server: the error names the secret and the command, with no traceback. → Task 2
2. A command prints bytes that are not text (`head -c 32 /dev/urandom`): clean error, nothing stored. → Task 2
3. `$MCP_TOKEN` and `$MCP_TOKEN_2` in one app (coach): each link gets its own token. → Task 1
4. `npd secret set` before the app is cloned, or with an unreadable `npd.toml`: still stores the value, prints no link. → Task 3
5. A stored value that is empty (allowed at a prompt): `secret show` says so rather than printing a link with no token. → Task 3

---

### Task 1: Parse the table form, and format a shown secret

**Files:** Modify `src/npd/config.py`, `src/npd/secrets.py`, `src/npd/dev.py`, `src/npd/commands.py` (`_collect_secrets` uses `.description`). Test `tests/test_config.py`, `tests/test_secrets.py`; `tests/test_dev.py` must pass unchanged.

**Interfaces, produces:**
- `config.SecretConfig(description: str, command: str | None = None, show: str | None = None)`, frozen
- `AppConfig.secrets: dict[str, SecretConfig]`
- `secrets.shown(name: str, secret: SecretConfig, value: str) -> str | None`: `show` with `$NAME` replaced; `NAME=value` when there is only a `command`; `None` when hidden
- `secrets.missing_secrets(declared: Iterable[str], existing)`

- [ ] Failing tests:
  - `test_a_secret_can_name_a_command_and_what_to_show`: all three fields parsed
  - `test_a_plain_string_secret_is_just_a_description`: `SecretConfig("desc")`
  - each a `ConfigError`: unknown key; no `description`; non-string field; empty `command`; `command` with an unclosed quote; `show` without `$NAME`; `show` with only `$NAME_2`; `show` with any other `$`
  - `test_a_command_may_contain_quotes`
  - `test_a_shown_secret_replaces_only_its_own_whole_name`, `test_a_generated_secret_without_show_is_its_name_and_value`, `test_a_prompted_secret_without_show_is_hidden`, `test_a_value_with_backslashes_is_shown_exactly`
- [ ] Run and see them fail; implement; run the whole suite.

### Task 2: Generate on deploy, and show what was set

**Files:** Modify `src/npd/commands.py`. Test `tests/test_commands.py`.

**Interfaces, produces:**
- `_generate_secret(name: str, command: str, repo: Path, *, runner: Runner) -> str`, raises `ValueError`
- `_collect_secrets(config, repo, *, paths, runner, prompt) -> list[str]`: names set in this run; commands run before prompts, and one merge happens at the end
- `_show_fresh(config, names, *, paths) -> None`: prints `<app>: <line>` for each showable non-empty value, only if `sys.stdout.isatty()`

- [ ] Failing tests:
  - `test_install_generates_a_secret_without_prompting`: value stored without its newline, command ran in the clone, output has `generated MCP_TOKEN (npd secret show <app> prints it)`
  - `test_a_generated_secret_is_shown_at_the_end_on_a_terminal`: the last line is the link
  - `test_a_generated_secret_is_never_printed_without_a_terminal`: value absent from stdout and stderr
  - `test_the_link_is_still_shown_after_a_failed_health_check`
  - `test_a_later_update_neither_regenerates_nor_shows_a_secret`
  - `test_an_update_generates_a_newly_declared_secret`
  - `test_a_bad_command_stores_nothing`: exit 1, empty output, two lines; prompted values are not stored either, no build ran, stdout not in the error
  - `test_a_command_that_is_not_installed_names_the_secret`, `test_a_command_that_prints_bytes_is_refused`
- [ ] Run and see them fail; implement; run the whole suite.

### Task 3: `npd secret show`, and showing after `secret set`

**Files:** Modify `src/npd/commands.py`, `src/npd/cli.py`. Test `tests/test_commands.py`, `tests/test_cli.py`.

**Interfaces, produces:** `commands.show_secrets(name: str, *, paths: Paths, runner: Runner) -> int`; CLI `npd secret show <name>`, which does not take the lock.

- [ ] Failing tests:
  - `test_secret_show_prints_showable_secrets_and_hides_the_rest`: works without a terminal; the password's value is absent and its name is listed as hidden
  - `test_secret_show_says_when_a_secret_has_no_value_or_an_empty_one`
  - `test_secret_show_with_no_declared_secrets_says_so`
  - `test_secret_set_shows_the_link_on_a_terminal`, and not without one
  - `test_secret_set_still_works_when_the_npd_toml_is_unreadable`
  - `test_secret_show_does_not_wait_for_a_deploy`: `main` succeeds with `exclusive` patched to raise
- [ ] Run and see them fail; implement; run the whole suite.

### Task 4: Document and check for real

**Files:** Modify `README.md` (config sample, Secrets, command list, Deploy on push), `CLAUDE.md` (the terminal rule).

- [ ] Write the docs.
- [ ] Run the real `openssl rand -hex 32` through `RealRunner` and the CLI's `secret show` against a temp `--root`.
- [ ] Confirm that units rendered from the existing apps' `npd.toml` files are identical before and after.
