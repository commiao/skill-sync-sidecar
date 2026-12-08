# Skill Sync Sidecar

Skill Sync Sidecar is a WebDAV-backed tool for scanning, validating, staging, and syncing agent skills across local tools such as cc-switch, skillshub, Codex, Cursor, Claude Code, Qoder, 豆包 (Doubao), WorkBuddy, DeepSeek Harness, and OpenClaw.

The MVP keeps writes behind explicit confirmation flags:

- `scan`: discover local `SKILL.md` packages and emit normalized records.
- `status`: summarize counts, sources, risks, and duplicate skill ids.
- `ops-status`: summarize daemon state, base record, remote snapshot, sync plan, and optional OpenClaw reconcile state.
- `dashboard`: serve a read-only local web dashboard backed by `ops-status`, with device and tool inventory sections.
- `gateway`: serve the same dashboard from WebDAV directly, for NAS or always-on observer hosts.
- `local-skill-analyze`: analyze a local skill directory, infer manifest metadata, and preview local tool installs.
- `local-skill-install`: install one local skill into selected local tool roots with generated manifest metadata and backup records.
- `local-skill-publish`: save one installed local skill to the central snapshot without applying unrelated conflicts. The command keeps the historical `publish` name, while the dashboard presents this action as **保存到共享库**.
- `openclaw-gate`: evaluate the latest read-only OpenClaw reconcile report before any peer-writer apply.
- `doctor`: validate skill metadata, size, file count, symlinks, risky shell patterns, local absolute path references, and referenced package files that are missing.
  - `--suggest-external-references`: print `manifest.json` suggestions for `external_references` from current `missing_referenced_package_file` findings.
- `snapshot`: write a local WebDAV-ready snapshot directory with `index.json` and per-skill zip archives.
- `remote-status`: read remote snapshot metadata.
- `push`: upload a local snapshot to a remote; dry-run unless `--yes` is provided.
- `pull-cache`: download a remote snapshot into a local cache without applying it.
- `diff`: compare two local snapshot directories.
- `stage`: safely extract a snapshot/cache into a staging directory without installing it.
- `apply --dry-run`: plan installation targets, backup paths, and scope-based skips without writing files.
- `apply --yes`: install allowed staged skills into an explicit target root and write rollback metadata.
- `rollback --yes`: restore a previous apply from its `.apply-record.json`.
- `sync-status`: compare local, remote, and last-applied hashes before deciding push, pull, or conflict.
- `sync-plan`: convert sync status into a dry-run plan that blocks conflicts by default.
- `sync-apply`: execute safe pull and push actions from the plan; dry-run unless `--yes` is provided.
- `conflict-package`: materialize local, remote, and base metadata for conflicts without applying changes.
- `tombstone`: materialize non-destructive delete records for one-sided deletes without deleting files.
- `blocked-report`: materialize JSON/Markdown review reports for blocked sync-plan items.
- `sync-cycle`: run one safe remote download, status, plan, review-material, and optional apply cycle.
- `sync-daemon`: run repeated `sync-cycle` passes with explicit dry-run/yes mode and blocked-state stop behavior.

It does not modify tool databases. WebDAV uploads require `push --yes`, and local installs require `apply --yes`, `sync-apply --yes`, `sync-cycle --yes`, or `local-skill-install --yes`.

Peer-specific runtime edits and private skills can be declared locally with `<skill-root>/.skill-sync-local-overrides.json`. These overrides affect sync comparison only; they are not packaged into WebDAV snapshots.

## Local Skill Manager

For day-to-day use, open the dashboard and start from the first card:

1. If the card says **现在不用做任何事**, leave it alone.
2. To add a local skill, click **管理本机 skill**, paste a skill folder or `SKILL.md` path, then follow the three visible steps: **开始** -> **安装到本机工具** -> **保存到共享库**.
3. To save a device update, click the card's recommended button. The dashboard first runs a read-only check, then asks for confirmation before writing to the shared library.
4. If a save action says **开启保存权限**, the dashboard is still safe to use: it will show the local executor setup note and will not write the shared library.
5. If an install/remove action says **开启本机写入**, it only affects the current device's tool skill folders after confirmation; it does not enable shared-library saving.

Sidecar infers metadata, scope, targets, risk, and install destinations. Users should not hand-write metadata files, copy files between tool roots, or remember low-level flags.

The first screen is intentionally simple. Tool matrices, version details, raw queues, and diagnostics live behind **详情和高级操作**. Inside the Skill list, start from the four workbench buttons; the full per-skill list stays behind **查看 skill 列表和安装勾选** until you need to act on individual skills.

The local browser executor must be running for dashboard actions:

```bash
cd /Users/mac/work-ai/skill-sync-sidecar
PYTHONPATH=src python3 -m skill_sync_sidecar operator-executor \
  --repo-root "$PWD" \
  --allow-local-writes
```

`--allow-local-writes` only permits writes to local tool skill roots after the dashboard confirmation prompt. It does not enable WebDAV saving. Start with `--allow-publish` separately when central writes are intended; the flag name is kept for CLI compatibility.

The launchd helper enables local installs by default and keeps central shared-library saving disabled unless requested:

```bash
scripts/install-operator-executor-launchd.sh

SKILL_SYNC_EXECUTOR_ALLOW_PUBLISH=1 \
  scripts/install-operator-executor-launchd.sh
```

Use `SKILL_SYNC_DEVICE_ID` and `SKILL_SYNC_DEVICE_NAME` when installing the helper or peer-status publisher on another client so the dashboard labels the current device and its Agent report consistently.

CLI equivalents remain available for automation:

```bash
python3 -m skill_sync_sidecar local-skill-analyze \
  --path /Users/mac/.codex/skills/read-wechat-article

python3 -m skill_sync_sidecar local-skill-install \
  --path /Users/mac/.codex/skills/read-wechat-article \
  --dry-run

python3 -m skill_sync_sidecar local-skill-publish \
  --path /Users/mac/.codex/skills/read-wechat-article \
  --webdav-config \
  --prefix skill-sync-sidecar-dev/current-mac \
  --dry-run
```

Tool target paths come from the code that runs, so `local-skill-install --yes` refuses to run from a development checkout. Run it from the installed release (`cd ~/.local/share/skill-sync-sidecar/current && PYTHONPATH=src python3 -m skill_sync_sidecar ...`); the first output line, `code: ...`, says which code is running. `--allow-dev-tree` overrides this for a checkout you mean to use.

## Install

From a checked-out repository:

```bash
python3 -m pip install .
skill-sync --version
```

From the GitHub repository:

```bash
python3 -m pip install "git+https://github.com/commiao/skill-sync-sidecar.git"
```

For release artifacts, use the wheel attached to the GitHub Release when available.

## Quick Start

```bash
python3 -m skill_sync_sidecar status
python3 -m skill_sync_sidecar ops-status --allow-new
python3 -m skill_sync_sidecar ops-status --allow-new --writer-policy pull-only --blocked-report ./blocked-report/blocked-report.json
python3 -m skill_sync_sidecar dashboard --allow-new --writer-policy pull-only --peer-status oc-vps=./openclaw-status.json
python3 -m skill_sync_sidecar gateway --webdav-config --prefix skill-sync-sidecar-dev/current-mac --host 127.0.0.1 --port 8877
python3 -m skill_sync_sidecar monitor-summary --brief
python3 -m skill_sync_sidecar local-skill-analyze --path ~/.codex/skills/read-wechat-article
python3 -m skill_sync_sidecar local-skill-install --path ~/.codex/skills/read-wechat-article --dry-run
python3 -m skill_sync_sidecar local-skill-publish --path ~/.codex/skills/read-wechat-article --webdav-config --prefix skill-sync-sidecar-dev/current-mac --dry-run
scripts/refresh-openclaw-peer-status.sh
scripts/install-openclaw-peer-status-launchd.sh
python3 -m skill_sync_sidecar openclaw-gate --fail-on-blocked
python3 -m skill_sync_sidecar openclaw-gate --require-complete --fail-on-blocked
python3 -m skill_sync_sidecar scan --json
python3 -m skill_sync_sidecar doctor
python3 -m skill_sync_sidecar doctor --suggest-external-references
python3 -m skill_sync_sidecar snapshot --out ./snapshot-preview
python3 -m skill_sync_sidecar push --snapshot-dir ./snapshot-preview --remote file:///tmp/skill-sync-remote
python3 -m skill_sync_sidecar push --snapshot-dir ./snapshot-preview --remote file:///tmp/skill-sync-remote --yes
python3 -m skill_sync_sidecar pull-cache --remote file:///tmp/skill-sync-remote --out ./cache-preview
python3 -m skill_sync_sidecar diff --left ./cache-preview --right ./snapshot-preview
python3 -m skill_sync_sidecar stage --snapshot-dir ./cache-preview --out ./staging-preview --clean
python3 -m skill_sync_sidecar apply --staged-dir ./staging-preview/<snapshot-id> --target cc-switch-global --dry-run
python3 -m skill_sync_sidecar apply --staged-dir ./staging-preview/<snapshot-id> --target cc-switch-global --target-root /tmp/skill-sync-target --yes
python3 -m skill_sync_sidecar sync-status --local-root /tmp/skill-sync-target --remote-snapshot ./cache-preview --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json
python3 -m skill_sync_sidecar sync-plan --local-root /tmp/skill-sync-target --remote-snapshot ./cache-preview --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json --fail-on-blocked
python3 -m skill_sync_sidecar conflict-package --local-root /tmp/skill-sync-target --remote-snapshot ./cache-preview --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json --out ./conflicts
python3 -m skill_sync_sidecar tombstone --local-root /tmp/skill-sync-target --remote-snapshot ./cache-preview --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json --out ./tombstones
python3 -m skill_sync_sidecar blocked-report --local-root /tmp/skill-sync-target --remote-snapshot ./cache-preview --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json --writer-policy pull-only --out ./blocked-report
python3 -m skill_sync_sidecar sync-apply --local-root /tmp/skill-sync-target --remote-snapshot ./cache-preview --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json --dry-run
python3 -m skill_sync_sidecar sync-apply --local-root /tmp/skill-sync-target --remote-snapshot ./cache-preview --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json --yes
python3 -m skill_sync_sidecar sync-cycle --local-root /tmp/skill-sync-target --remote file:///tmp/skill-sync-remote --prefix snapshots/current --cache-dir ./cache-preview --work-dir ./sync-work --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json --dry-run
python3 -m skill_sync_sidecar sync-daemon --local-root /tmp/skill-sync-target --remote file:///tmp/skill-sync-remote --prefix snapshots/current --cache-dir ./cache-preview --work-dir ./sync-work --state-file ./sync-work/state.json --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json --dry-run --max-cycles 1
python3 -m skill_sync_sidecar rollback --record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json --yes
python3 -m skill_sync_sidecar monitor-summary --url http://127.0.0.1:8765/api/overview --json
scripts/watch-sync-health-30m.sh
scripts/watch-sync-health-once.sh
scripts/openclaw-approved-push-batch-all.sh --source "oc-vps / OpenClaw" --print-ids-only
```

Current validation node status:

```bash
scripts/status-current.sh
```

Release gate:

```bash
scripts/verify-release.sh
```

Run against explicit roots:

```bash
python3 -m skill_sync_sidecar scan --root canonical="$HOME/Library/Application Support/skill-sync-sidecar/skills" --root codex=~/.codex/skills
```

## Default Roots

The sidecar scans existing local roots when they exist:

- `~/Library/Application Support/skill-sync-sidecar/skills`（本机正本；Linux 为 `$XDG_DATA_HOME/skill-sync-sidecar/skills`）
- `~/.cc-switch/skills`（过渡期的 fanout 目标；未迁移的设备上仍是正本）
- `~/.codex/skills`
- `~/.agents/skills`
- `~/.cursor/skills`（Cursor 的用户技能目录。`~/.cursor/skills-cursor` 是 Cursor
  自己的内置区，由它托管，不作为写入目标；Cursor 两个目录都会加载）
- `~/.claude/skills`
- `~/.qoder/skills`
- `~/Doubao/skills`（豆包桌面版）
- `~/.workbuddy/skills`（WorkBuddy）
- `~/.dsh/skills`

## Canonical Local Root

Cutting a device over from `~/.cc-switch/skills` to the sidecar's own root, step by step with checkpoints and rollback: [docs/canonical-root-cutover-runbook.md](docs/canonical-root-cutover-runbook.md).

The sync daemon treats one directory as this device's canonical copy. It is `local_root` in the sidecar config, and `~/.cc-switch/skills` on a device that has not migrated. The sidecar is meant to replace cc-switch, so the canonical copy moves to the sidecar's own root (`~/Library/Application Support/skill-sync-sidecar/skills` on macOS, `$XDG_DATA_HOME/skill-sync-sidecar/skills` elsewhere):

```bash
python3 -m skill_sync_sidecar local-root-migrate --dry-run   # then --yes
```

`--yes` copies the old root, then checks that every skill's `content_hash` matches and that the sync actions against the current central snapshot and base record are the same as for the old root. Only then does it write `local_root`; on any mismatch it deletes the copy and leaves the config alone. Backups and old base records stay in the old root. It does not touch launchd: services that pass `--local-root` explicitly keep the old root until they are switched, and `ops-status`, `dashboard`, `publish-peer-status` and `local-skill-publish` use the configured root only when `--local-root` is omitted. After migration, `local-skill-install` also writes into the canonical root (tool id `sidecar`).

### Other Paths In The Sidecar Config

The operator executor reads three more locations from the same config, with defaults equal to the values it used to hardcode:

| Key | Default | Meaning |
|---|---|---|
| `remote_snapshot` | `~/public-sync/skill-sync-sidecar-dev/current-mac` | Local copy of the central snapshot |
| `remote_prefix` | `skill-sync-sidecar-dev/current-mac` (`SKILL_SYNC_PREFIX` still wins) | Remote path prefix for publishes |
| `base_record` | `~/Library/Application Support/skill-sync-sidecar/base-record.json` on macOS | Base record shared with sync-daemon |

CLI commands keep their own `--remote-snapshot` / `--prefix` / `--base-record` defaults; launchd jobs pass them explicitly.

## Fan-out To Tools

`fanout` places the canonical root into each tool:

```bash
python3 -m skill_sync_sidecar fanout --dry-run            # plan, changes only
python3 -m skill_sync_sidecar fanout --dry-run --all-items --tool codex
python3 -m skill_sync_sidecar fanout --yes                # execute
python3 -m skill_sync_sidecar fanout-rollback --record <run record> --dry-run   # then --yes
```

`--yes` takes a per-tool lock, re-plans inside it, moves anything it replaces to `fanout/backups/<run_id>/` under the sidecar state directory (the last 5 runs are kept; nothing is written into the tool root besides the entries themselves), and writes `fanout/runs/<run_id>.json`. Rollback undoes a run in reverse order and skips entries that changed after the run. Re-running is idempotent.

**From the daemon.** `sync-daemon --fanout` runs fanout after every cycle that leaves the canonical root consistent (`complete`, `blocked` or `dry_run`, not `error`), but only when it is due: the canonical fingerprint changed (every skill, nested ones included), `--fanout-interval-seconds` (default 3600) passed, or the previous run had failures. With `--dry-run` it only plans. A fanout failure is recorded in the cycle (`cycles[].fanout` in the state file) and never fails the sync. It is off unless `--fanout` is passed.

Content comparisons in fanout hash the whole tree, nested skills included; the scanner's per-skill hash leaves nested skills out, which would make a stale Cursor copy of a bundle like `gstack` look current.

**Read-only canonical.** Once any tool links to the canonical root, an edit made "in the tool" is an edit to the canonical copy, which sync-daemon pushes to the central library within minutes. So after a run that leaves links in place, the canonical skill directories and files lose their write bits: an in-place edit fails with a permission error instead of spreading. The sidecar lifts the protection itself when it replaces or moves a skill. Disable with `"fanout": {"protect_canonical": false}`.

- Tools: Codex, Claude Code, Qoder, DeepSeek Harness and (while cc-switch is retired) `~/.cc-switch/skills` get a **symlink** to the canonical skill directory; Cursor, 豆包 (Doubao), and WorkBuddy get a **copy** until they are verified to load symlinked skills. Override per tool with `fanout.tools.<id>.mode` (`link`/`copy`) or `"enabled": false` in the sidecar config.
- A skill whose manifest declares `targets` goes to those tools. A skill without declared targets is only **maintained where it already is**; it is never added to a new tool (placing all undeclared skills everywhere would add 44–46 skills to every tool on the current Mac).
- Ownership: a symlink into the canonical root is sidecar-managed; copies are tracked in `fanout/<tool>.json` under the sidecar state directory.
- Never touched: skills not in the canonical root, symlinks owned by other managers (e.g. `~/.agents/skills`), same-name skills whose content differs (reported as `conflict`), project-scope skills, skills with error-level risk.
- Same-content directories and symlinks into `~/.skillshub` / `~/.cc-switch/skills` are adopted (for adoption, differences only in `manifest.json` or dotfiles such as `.gitignore` do not count) (`replace_dir_with_link`, `relink`); dangling links into the canonical root are removed.

Explicit shared skill selections can also resolve user-installed and active
plugin skills for several tools, without using one tool as the source library.
See [Shared skill mappings](docs/shared-skill-mappings.md) for configuration,
preview/apply, conflict rules, rollback and separate client-loading verification.

## Sync Boundary

The sync unit is a skill package, not an entire application state. API keys, accounts, local provider settings, and tool-specific runtime caches are out of scope.

Skill packages can be global or project-scoped:

- Global skills are portable across tools and devices.
- Project skills live under a repository, usually `skills/<skill-id>/`, and depend on that project's code context.

See [docs/manifest-v0.md](docs/manifest-v0.md) for the canonical metadata contract.
See [docs/operations.md](docs/operations.md) for WebDAV smoke tests, daemon rollout, and launchd/systemd templates.
See [docs/nas-gateway-deployment.md](docs/nas-gateway-deployment.md) for the NAS/Docker gateway deployment path.
See [docs/agent-day2-runbook.md](docs/agent-day2-runbook.md) for Mac/OpenClaw Agent operation, recovery, and count interpretation.
See [docs/acceptance-report.md](docs/acceptance-report.md) for the current MVP validation evidence and safety boundary.
See [docs/release.md](docs/release.md) for the package smoke test and release checklist.

Generated or bulky directories are excluded from hashing and future packaging:

- `.cache`, `.git`, `.hg`, `.next`, `.pytest_cache`, `.ruff_cache`, `.svn`, `.tox`, `.venv`
- `__pycache__`, `build`, `dist`, `logs`, `node_modules`, `target`, `tmp`, `venv`

## WebDAV Configuration

HTTP(S) remotes use Basic Auth from environment variables:

```bash
export SKILL_SYNC_WEBDAV_USER="..."
export SKILL_SYNC_WEBDAV_PASSWORD="..."
python3 -m skill_sync_sidecar remote-status --remote "https://example.com/dav/cc-skill-sync"
```

Credentials are never printed. Use `--username-env` and `--password-env` to point at different environment variables.

To keep credentials out of the command line, give the sidecar its own config and pass `--webdav-config`:

```bash
# Import URL/username from cc-switch and store the password in the macOS Keychain
python3 -m skill_sync_sidecar config-init --from-cc-switch --dry-run   # then --yes

python3 -m skill_sync_sidecar remote-status \
  --webdav-config \
  --prefix "skill-sync-sidecar-dev/test"
```

The config lives at `~/Library/Application Support/skill-sync-sidecar/config.json` on macOS and `$XDG_CONFIG_HOME/skill-sync-sidecar/config.json` (default `~/.config/...`) elsewhere; `SKILL_SYNC_CONFIG` overrides the path. It holds only the URL and username. The password comes from `password_source`, exactly one of `{"keychain": {"service": ..., "account": ...}}`, `{"env": "VAR"}` or `{"file": "/path"}` (the file must be mode 600); a plaintext `password` field is rejected.

While a machine has no sidecar config, `--webdav-config` falls back to `~/.cc-switch/settings.json` and prints a notice. A config file that exists but is invalid is an error, never a silent fallback. `--cc-switch-webdav` remains as a legacy flag that always reads cc-switch; the sidecar is meant to replace cc-switch, so new scripts should use `--webdav-config`.

`push` is safe by default:

```bash
# Dry-run only
python3 -m skill_sync_sidecar push \
  --snapshot-dir ./snapshot-preview \
  --webdav-config \
  --prefix "skill-sync-sidecar-dev/test"

# Actually uploads
python3 -m skill_sync_sidecar push \
  --snapshot-dir ./snapshot-preview \
  --webdav-config \
  --prefix "skill-sync-sidecar-dev/test" \
  --yes
```

`pull-cache` only downloads to a cache directory. It does not install or overwrite local tool directories.

For HTTP(S) uploads, `--prefix` is required and uploads to `cc-switch-sync` are refused by default.

Run the repeatable WebDAV smoke test after changing remote, sync-cycle, or sync-daemon behavior:

```bash
scripts/webdav-smoke.sh "skill-sync-sidecar-dev/smoke-$(date +%Y%m%d%H%M%S)"
```

The smoke test uploads only synthetic data under the provided dev prefix. It checks a zero-skill canary, a synthetic `sync-cycle` install, and a synthetic `sync-daemon --max-cycles 1` install into `/private/tmp`.

Run the real local root through a non-network dry run before uploading private skill content anywhere:

```bash
scripts/local-real-dryrun.sh   # 默认用配置里的本机正本
```

This packages the real local root, pushes it to a file-backed remote under `/private/tmp`, and runs `sync-daemon --dry-run --max-cycles 1` with a state file. It does not upload private skills to WebDAV.

After explicit approval to upload private skill content, run the real WebDAV dry-run:

```bash
SKILL_SYNC_ALLOW_PRIVATE_WEBDAV_UPLOAD=1 \
  scripts/real-webdav-dryrun.sh "" "skill-sync-sidecar-dev/real-$(hostname -s)-$(date +%Y%m%d%H%M%S)"
```

This uploads the real local root to the provided WebDAV prefix, reads it back, and runs `sync-daemon --dry-run --max-cycles 1` with a state file. It still does not install a daemon or write changes into the source skill root.

Install the current macOS device as a launchd service:

```bash
SKILL_SYNC_ALLOW_PRIVATE_WEBDAV_UPLOAD=1 \
SKILL_SYNC_DAEMON_MODE=yes \
SKILL_SYNC_PREFIX=skill-sync-sidecar-dev/current-mac \
  scripts/install-current-launchd.sh
```

The current installed service writes status to:

```text
~/Library/Application Support/skill-sync-sidecar/state.json
```

## Apply and Rollback

`apply --dry-run` is the normal inspection step:

```bash
python3 -m skill_sync_sidecar apply \
  --staged-dir ./staging-preview/<snapshot-id> \
  --target cc-switch-global \
  --target-root /tmp/skill-sync-target \
  --dry-run
```

`apply --yes` writes only to an explicit target root. For `cc-switch-global`, omitting `--target-root` is refused so the sidecar cannot accidentally overwrite `~/.cc-switch/skills`.

```bash
python3 -m skill_sync_sidecar apply \
  --staged-dir ./staging-preview/<snapshot-id> \
  --target cc-switch-global \
  --target-root /tmp/skill-sync-target \
  --yes
```

Every real apply writes a rollback record under:

```text
<target-root>/.skill-sync-backups/<apply-id>/.apply-record.json
```

Rollback restores replaced skills from backup and removes newly installed skills:

```bash
python3 -m skill_sync_sidecar rollback \
  --record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json \
  --yes
```

## Conflict Detection

Before automatic sync, compare three states:

- `local`: the installed target root currently on this machine.
- `remote`: the downloaded WebDAV snapshot/cache.
- `last-applied`: the `.apply-record.json` from the last successful apply.

```bash
python3 -m skill_sync_sidecar sync-status \
  --local-root /tmp/skill-sync-target \
  --remote-snapshot ./cache-preview \
  --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json \
  --fail-on-conflict
```

Actions mean:

- `unchanged`: local and remote both match the last-applied base.
- `pull`: remote changed, local did not.
- `push`: local changed, remote did not.
- `conflict`: local and remote both changed differently.
- `local_new` / `remote_new`: no base exists for that skill yet.
- `local_deleted` / `remote_deleted`: one side deleted a skill while the other still matches base.

Old apply records without `content_hash` are refused as a sync base; re-run `apply --yes` with the current sidecar to create a usable base record.

When conflicts exist, materialize them before resolving:

```bash
python3 -m skill_sync_sidecar conflict-package \
  --local-root /tmp/skill-sync-target \
  --remote-snapshot ./cache-preview \
  --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json \
  --out ./conflicts
```

Each conflict package contains:

- `metadata.json`: conflict reason, local/remote/base hashes, and source paths.
- `local/`: the current local skill files, when present.
- `remote/`: the staged and hash-verified remote skill files, when present.
- `base.json`: common ancestor hash and last-applied record reference. Full base files are copied only when the old source path is still available.

The command also writes `conflict-index.json` under the output directory.

One-sided deletes are not executed directly. Create tombstone records first:

```bash
python3 -m skill_sync_sidecar tombstone \
  --local-root /tmp/skill-sync-target \
  --remote-snapshot ./cache-preview \
  --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json \
  --out ./tombstones
```

Each tombstone contains `tombstone.json`, `base.json`, and whichever side still has material (`local/` or `remote/`). Tombstones are non-destructive markers; they do not delete local files or remove remote archives. Later delete execution should consume these records with an explicit retention and rollback gate.

When blocked items are caused by policy rather than content conflicts, materialize a review report:

```bash
python3 -m skill_sync_sidecar blocked-report \
  --local-root /tmp/skill-sync-target \
  --remote-snapshot ./cache-preview \
  --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json \
  --writer-policy pull-only \
  --out ./blocked-report
```

The command writes `blocked-report.json` and `blocked-report.md`. It classifies blocked items as `writer_policy`, `conflict`, `delete_review`, `new_skill_review`, or `manual_review`, and includes the local/remote/base hashes plus a recommended next step. `sync-cycle` writes the same report under `--work-dir/blocked-report` whenever a cycle is blocked.

`sync-plan` turns the status into a dry-run execution plan:

```bash
python3 -m skill_sync_sidecar sync-plan \
  --local-root /tmp/skill-sync-target \
  --remote-snapshot ./cache-preview \
  --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json \
  --fail-on-blocked
```

By default it allows one-sided `pull` and `push`, but blocks conflicts, new skills, and deletions. Use `--allow-new` or `--allow-delete` only after reviewing the plan.

`sync-apply` is the first execution layer above `sync-plan`:

```bash
python3 -m skill_sync_sidecar sync-apply \
  --local-root /tmp/skill-sync-target \
  --remote-snapshot ./cache-preview \
  --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json \
  --dry-run
```

Real execution requires `--yes`. Pull actions stage and validate the remote snapshot, write through the same `apply` backup/rollback path, and emit a fresh `.apply-record.json`. Push actions require `--remote` or `--webdav-config`; before uploading, the sidecar verifies that the remote's current `index.json` still matches the local cache so a stale cache cannot overwrite another device's newer change. A successful push writes a `.skill-sync-bases/<sync-id>.json` base record that should be used as the next `--last-applied-record`.

```bash
python3 -m skill_sync_sidecar sync-apply \
  --local-root /tmp/skill-sync-target \
  --remote-snapshot ./cache-preview \
  --last-applied-record /tmp/skill-sync-target/.skill-sync-bases/<sync-id>.json \
  --remote file:///tmp/skill-sync-remote \
  --prefix snapshots/current \
  --yes
```

Project-scoped skills can be applied into a repository without treating them as global cc-switch skills:

```bash
python3 -m skill_sync_sidecar sync-apply \
  --target codex-project \
  --project-root /path/to/repo \
  --remote-snapshot ./cache-preview \
  --allow-new \
  --yes
```

For `codex-project`, `--local-root` defaults to `<project-root>/skills` and rollback metadata is written under `<project-root>/.skill-sync-backups`.

Peer-device roots that intentionally contain both global and project-scoped private skills should use `mixed-scope-root`:

```bash
python3 -m skill_sync_sidecar sync-apply \
  --target mixed-scope-root \
  --local-root ~/.cc-switch/skills \
  --remote-snapshot ./cache-preview \
  --allow-new \
  --dry-run
```

This keeps `cc-switch-global` and `codex-project` strict for pure adapter roots while giving governed mixed roots, such as `~/.cc-switch/skills` or `/home/admin/clawd/skills`, an explicit route for both scopes.

`sync-cycle` is the one-shot automation layer. It always downloads the remote snapshot into `--cache-dir`, builds `sync-status` and `sync-plan`, and writes conflict packages or tombstones under `--work-dir` when needed. With `--dry-run` it stops there. With `--yes`, it executes only the same safe `sync-apply` subset: one-sided pull/push actions with no blocked items, no conflicts, and no delete propagation.

```bash
python3 -m skill_sync_sidecar sync-cycle \
  --local-root /tmp/skill-sync-target \
  --remote file:///tmp/skill-sync-remote \
  --prefix snapshots/current \
  --cache-dir ./cache-preview \
  --work-dir ./sync-work \
  --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json \
  --dry-run

python3 -m skill_sync_sidecar sync-cycle \
  --local-root /tmp/skill-sync-target \
  --remote file:///tmp/skill-sync-remote \
  --prefix snapshots/current \
  --cache-dir ./cache-preview \
  --work-dir ./sync-work \
  --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json \
  --yes
```

`sync-daemon` repeats the same cycle on an interval. It defaults to stopping when a cycle is blocked, which prevents a conflict or pending delete from being retried forever without review. Use `--max-cycles` for finite tests or launch checks; omit it only when running under a process supervisor.

Writer policy controls which side is allowed to make automatic content changes:

- `push-pull`: default, preserves existing behavior and allows safe pulls and pushes.
- `pull-only`: allows WebDAV-to-local pulls but blocks local-to-WebDAV pushes.
- `push-only`: allows local-to-WebDAV pushes but blocks WebDAV-to-local pulls.
- `no-writes`: allows only no-op cycles.

For OpenClaw, use `--writer-policy pull-only` unless there is an explicit decision that OpenClaw may save local edits upstream. Under `pull-only`, local OpenClaw edits become blocked plan items and require review instead of being uploaded.

For OpenClaw, run the stricter gate before converting a dry-run service into a writable service:

```bash
python3 -m skill_sync_sidecar openclaw-gate --require-complete --fail-on-blocked
```

The default OpenClaw gate is compatible with supervised allowlist pulls. `--require-complete` additionally blocks when `remote_new` remains, so unattended writes only start after every canonical package has been reviewed or explicitly deferred elsewhere.

Before changing any OpenClaw service unit, run the finite writable rehearsal:

```bash
scripts/openclaw-writable-rehearsal.sh
```

The rehearsal first enforces the strict gate, then runs `sync-daemon --yes --max-cycles 1 --interval-seconds 0 --writer-policy pull-only`. It is intentionally a one-shot command and does not edit systemd units or install a long-running writable daemon.

When a peer root and the remote snapshot already match but no common base exists, adopt that state before long-running multi-writer sync:

```bash
python3 -m skill_sync_sidecar adopt-base \
  --local-root /home/admin/clawd/skills \
  --remote-snapshot /opt/skill-sync-sidecar/cache/openclaw-writable-rehearsal \
  --out /opt/skill-sync-sidecar/state/openclaw-base-record.json \
  --prefix skill-sync-sidecar-dev/current-mac \
  --dry-run
```

Use `--yes` only when the dry run reports `safe_to_adopt=true` and every item is `same_without_base`, `unchanged`, or `already_converged`. The resulting base record makes follow-up `sync-status --last-applied-record ...` report `unchanged` instead of `same_without_base`.

```bash
python3 -m skill_sync_sidecar sync-daemon \
  --local-root /tmp/skill-sync-target \
  --remote file:///tmp/skill-sync-remote \
  --prefix snapshots/current \
  --cache-dir ./cache-preview \
  --work-dir ./sync-work \
  --state-file ./sync-work/state.json \
  --last-applied-record /tmp/skill-sync-target/.skill-sync-backups/<apply-id>/.apply-record.json \
  --writer-policy pull-only \
  --dry-run \
  --interval-seconds 300 \
  --max-cycles 1
```

`sync-apply` refuses conflicts, deletions, project-to-global installs, global-to-project installs, and push attempts where the remote has drifted since `pull-cache`.

### Canary Check

When policy or security review blocks uploading real skills, validate WebDAV write/read with a zero-skill canary snapshot first:

```bash
python3 -m skill_sync_sidecar snapshot \
  --root canary=/private/tmp/skill-sync-empty-root-does-not-exist \
  --out webdav-canary-preview \
  --label webdav-canary

python3 -m skill_sync_sidecar push \
  --snapshot-dir webdav-canary-preview \
  --webdav-config \
  --prefix "skill-sync-sidecar-dev/canary-<timestamp>" \
  --yes

python3 -m skill_sync_sidecar remote-status \
  --webdav-config \
  --prefix "skill-sync-sidecar-dev/canary-<timestamp>"

python3 -m skill_sync_sidecar pull-cache \
  --webdav-config \
  --prefix "skill-sync-sidecar-dev/canary-<timestamp>" \
  --out webdav-canary-cache
```

This only uploads `index.json` with `total: 0`. It proves WebDAV credentials and path handling without transferring local skill content.

### Real Skill Upload Handoff

Uploading a real snapshot transfers local skill content to WebDAV. If an automated agent is blocked by data-transfer policy, run the command manually from a trusted terminal:

```bash
python3 -m skill_sync_sidecar push \
  --snapshot-dir snapshot-preview \
  --webdav-config \
  --prefix "skill-sync-sidecar-dev/<timestamp>" \
  --yes
```

## Roadmap

1. Read-only scanner and doctor.
2. Local WebDAV-ready snapshot export.
3. WebDAV remote inventory, dry-run push, and pull-cache.
4. Remote diff against local snapshot.
5. `push` with conflict detection and risk gate.
6. Real `apply --yes` with backup and rollback.
7. Tool adapters for skillshub, Codex project roots, and OpenClaw packaging details.

## Acceptance Cases

- `cc-switch` global snapshot: 91 discoverable `SKILL.md` packages, 91 remote archives, clean round-trip diff.
- `libtv-m-forward` project skill: `libtv-m/skills/libtv-m-forward/`, `scope=project`, scripts included, generated files excluded, no global install by default.
