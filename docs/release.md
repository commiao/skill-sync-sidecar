# Skill Sync Sidecar Release Checklist

Use this checklist before handing a build to another device or packaging a tagged release.

## Preflight

Run the full release gate:

```bash
scripts/verify-release.sh
```

For non-Mac or CI environments that do not have the current validation node paths, skip the operational gate:

```bash
SKILL_SYNC_SKIP_OPS_STATUS=1 scripts/verify-release.sh
```

The full gate expands to:

```bash
PYTHONPATH=src PYTHONPYCACHEPREFIX=/private/tmp/skill-sync-pycache \
  python3 -m unittest discover -s tests

PYTHONPATH=src PYTHONPYCACHEPREFIX=/private/tmp/skill-sync-pycache \
  python3 -m compileall -q src tests
```

Build the release artifacts locally with the same script used by GitHub Actions:

```bash
RELEASE_TAG=v0.1.3 scripts/build-release-assets.sh
```

CI can opt into build dependency installation:

```bash
SKILL_SYNC_INSTALL_BUILD_DEPS=1 RELEASE_TAG=v0.1.3 scripts/build-release-assets.sh
```

## Package Smoke

```bash
scripts/package-smoke.sh
```

The smoke script builds a wheel without network build isolation, installs it into a clean venv under `/private/tmp`, then verifies:

- `skill-sync --version`
- `skill-sync status`
- `skill-sync snapshot`
- `skill-sync remote-status` against a file remote

## Operational Gate

```bash
scripts/status-current.sh
```

The gate must be green before a release is promoted from the current Mac validation node.

## Formal human batch: NAS Gateway

The task-hub release board is the production entry for the `skill-sync-sidecar`
project. Its fleet-ops manifest entry publishes **only NAS Gateway**. It does not
switch the Mac sidecar runtime or restart observers, Harness or OpenClaw.

1. Merge reviewed source into main. Deploy fleet-ops with the manifest entry and
   batch-ID forwarding before expecting the worker to advertise this project.
2. Refresh the release collector's actual `origin/main` observation and wait for
   fresh worker capabilities. A human selects `skill-sync-sidecar` on the task-hub
   release board and clicks deploy. Agents must not create batches as a human.
3. The existing worker freezes the displayed full main SHA into
   `release/<batch-id>`, runs lightweight preflight for the whole selected batch,
   then runs `bash scripts/verify-release.sh full` in an independent checkout.
   The normal operational gate is required; the dashboard-only exception and
   `SKILL_SYNC_SKIP_OPS_STATUS` are not production bypasses for this entry.
4. After a recorded full-test pass, the worker calls
   `python3 scripts/release-nas-gateway.py <same-full-sha>`, passing its actual
   batch ID in `FLEET_OPS_DEPLOY_BATCH_ID`. The publisher independently reads the
   live batch and requires its frozen SHA, dedicated worker claim, preflight and
   full-test passes. It cannot create or claim a batch.
5. Accept the batch events together with the actual NAS source, image, HTTP and
   protected-service checks. A script exit alone is not complete acceptance.

The publisher rejects a dirty or mismatched checkout, non-mainline source,
changed Compose, unsafe archive paths and production source/config drift.
It backs up the deployed source and private runtime, probes the old and new
images in disposable isolated containers, then switches only Gateway under a
service lock. Failed cutover restores old source/config/image and verifies the
old HTTP page and protected containers; failed rollback retains the lock for
manual reconciliation. Do not delete that lock or retry an interrupted batch
without checking the actual production state.

Local receipts are private under
`~/.local/state/skill-sync-sidecar/nas-releases/<attempt>/release.json`; full test
and deployment logs are under
`~/.local/state/fleet-ops/deployment-batches/`. NAS backups and probe/check logs
remain in the private deployment root's `backups/<release-id>/`. Runtime archives
and full container inspection contain secrets and must remain private on NAS.
Archive sanitized batch snapshots, exact commits, test counts, receipt and
post-release measurements in the private fleet-ops evidence directory for the
current task. Never commit credentials or actual personal inventories here.

A verified release updates the collector's source-drift measurement for this
NAS surface. That observation does not claim a Mac runtime release. The Mac
release procedure below remains separate.

## Mac installed release

The Mac runtime is `~/.local/share/skill-sync-sidecar/current`, a link to
`releases/<sha>/`. Releasing switches the link; it does not touch processes that
are already running. A long-running Python job keeps the code it imported at
startup until it is restarted, so a release that does not restart them is not
live. On 2026-10-13 `com.skill-sync-sidecar` and `.dashboard` were still running
code from 2026-09-30, and `.operator-executor` was still using a release
directory that had already been pruned.

Release a main commit:

```bash
python3 ~/.local/share/fleet-ops/current/bin/mac-release.py skill-sync-sidecar \
  --repo ~/work-ai/skill-sync-sidecar --ref <main-sha>
```

After `current` has been switched, `mac-release.py` restarts (`launchctl kickstart
-k`) every job declared in [`mac-release.json`](../mac-release.json) at the repo
root. The release command used to need four `--reload` flags typed by hand; the
list now travels with the commit. This needs fleet-ops with declared-reload
support (fleet-ops T-0277); an older `mac-release.py` ignores the file and
restarts nothing.

| Label | How it runs | Restart on release |
| --- | --- | --- |
| `com.skill-sync-sidecar` | `sync-daemon`, one cycle every 300 s | yes, between cycles |
| `com.skill-sync-sidecar.operator-executor` | KeepAlive HTTP server, port 18765 | yes |
| `com.skill-sync-sidecar.dashboard` | KeepAlive HTTP server, port 8765 | yes |
| `com.skill-sync-sidecar.gateway` | KeepAlive HTTP server, port 8877 | yes |
| `com.skill-sync-sidecar.mac-peer-status` | `StartInterval` 300 s | no, each run starts fresh |
| `com.skill-sync-sidecar.nas-dashboard-export` | `StartInterval` 300 s | no, each run starts fresh |
| `com.skill-sync-sidecar.openclaw-peer-status` | `StartInterval` | no, each run starts fresh |

When you add a long-running job (an installer whose plist has no
`StartInterval`), add its label to `mac-release.json` and to this table.
`tests/test_mac_release_decl.py` derives the resident jobs from `scripts/` and
fails if the declaration does not match.

`sync-daemon` must not be killed in the middle of a cycle. Its entry carries
`when_idle: scripts/sync-daemon-idle.py`, which `mac-release.py` polls from the
release directory (up to 360 s) and restarts the daemon only once it exits 0:
no `active_cycle` in `state.json` and the next cycle more than 60 s away. If it
never sees a gap, it leaves the daemon running, exits 3 and prints the
`launchctl kickstart -k gui/$(id -u)/com.skill-sync-sidecar` command to run in
the next gap. Exit 3 means `current` was switched but some job is still on old
code; it is not a success.

`--no-reload` skips the declared jobs. Use it only when you will restart them
yourself.

After the release, check the running processes, not the files on disk:

```bash
python3 ~/.local/share/fleet-ops/current/bin/mac-release.py skill-sync-sidecar \
  --repo ~/work-ai/skill-sync-sidecar --check
for l in com.skill-sync-sidecar com.skill-sync-sidecar.operator-executor \
         com.skill-sync-sidecar.dashboard com.skill-sync-sidecar.gateway; do
  pid=$(launchctl list | awk -v l="$l" '$3==l{print $1}')
  echo "$l pid=$pid started=$(ps -o lstart= -p "$pid")"
done
curl -s http://127.0.0.1:18765/healthz   # repo_root must be .../skill-sync-sidecar/current
```

- Every start time must be later than the release.
- The executor must report the `current` path, not a `releases/<sha>` path.
- The first `sync-daemon` cycle after the restart must be `complete` with no
  `blocked` items.

## Read-only NAS dashboard release

The NAS Gateway is a read-only dashboard/aggregator. A release that changes
only its dashboard presentation must not be blocked by unrelated skill-sync
review items, but it may use the exception only through this machine-checked
profile:

```bash
scripts/verify-release.sh nas-dashboard-only
```

When main contains unrelated changes that are not part of this NAS release, a
UI-only candidate can start from the already-deployed mainline commit. Confirm
that full commit against the actual NAS marker and source first, then use:

```bash
SKILL_SYNC_NAS_RELEASE_BASE=<verified-deployed-full-sha> scripts/verify-release.sh nas-dashboard-only
```

The explicit base must be an ancestor of both real fetched `origin/main` and the
candidate. The same full tests, compile, package smoke and path allowlist still
run. Merge the reviewed candidate into main before publishing; an alternate base
does not authorize unpublished code or unrelated runtime changes.

The profile belongs only to the `skill-sync-sidecar` project: its validator checks
the repository package identity before applying the service-specific allowlist.
Other projects use their own release contracts and the normal full gate.

The profile always runs the full tests, compile check, and package smoke test.
It rejects a dirty worktree and rejects every changed path outside its explicit
allowlist (the dashboard template, its tests, and the contract implementation
and documentation). It does **not** accept `SKILL_SYNC_SKIP_OPS_STATUS=1` as a
substitute. Changes to sync logic, WebDAV writes, device installs/removals, or
OpenClaw policy must use the normal full gate and a green sync status.

After deployment, verify the actual Gateway HTML contains the contract's new
markers as well as the deployed commit and health endpoints:

```bash
SKILL_SYNC_NAS_HTML_CHECKS='dashboard-sidebar,skills-hub-header,selectSkillsHubView,renderSkillsHubChrome' \
  scripts/verify-nas-gateway-deploy.sh <commit>
```

## OpenClaw pull-only deployment

Use the verified main commit with `scripts/release-openclaw.sh`. Its service drop-in
enables `SKILL_SYNC_OPENCLAW_PULL=1` for the pull-only mixed root. Only global
packages targeting OpenClaw are eligible. The root has no project binding.
Local changes, conflicts, other targets, protected installations and deletions
remain untouched. New installs still require the service's allow-new setting.

A blocked cycle may now have successful installs. Check the per-skill receipts,
failed pulls, report errors and out-of-scope list, then compare the next plan
against the persisted per-skill bases. Only verified installs or already equal
versions advance. The release backup restores service settings and code.
To undo content changes, pause the sync service, check for subsequent edits,
roll back the affected receipts and restore their prior bases before resuming.

### Automatic recovery for the NAS WebDAV connection

The OpenClaw sync unit also sets `SKILL_SYNC_OPENCLAW_RECOVERY=1`. Only live
pull-only reads on the configured NAS tailnet endpoint are eligible. Two
consecutive timeouts on one GET trigger a five-second TCP check. If it also
times out, the daemon asks Tailscale to rediscover paths and refresh the
network map, then uses the existing final GET attempt. No service restart,
alternate endpoint or extra write is involved. The service user needs its
existing noninteractive permission for these two commands. Each has an
eight-second deadline. An unsuccessful attempt still starts a 15-minute
cooldown in the running daemon.

Inspect the cycle's network_recovery field for the probe and command results.
The actual GET and sync outcome determine success. HTTP errors and content
conflicts never trigger recovery. Rolling back the unit drop-in and release
restores the previous behavior.

## GitHub Publish

Prerequisites:

- The destination repository exists.
- The local machine has Git SSH push permission, or `origin` already points at an authenticated HTTPS remote.
- The worktree is clean.
- The release tag exists locally.

Default publish target:

```bash
scripts/publish-github.sh
```

The default remote is:

```text
git@github.com:commiao/skill-sync-sidecar.git
```

Override it when publishing to another repository:

```bash
scripts/publish-github.sh git@github.com:<owner>/<repo>.git
```

The script pushes `main` and the tag selected by `SKILL_SYNC_RELEASE_TAG`
(`v0.1.3` by default).

## GitHub Release

The repository includes `.github/workflows/release.yml` for publishing release assets.

For new tags, pushing `v*` triggers the release workflow automatically. For an existing tag,
run the `release` workflow manually from GitHub Actions and enter the tag.

The workflow builds and uploads:

- `skill_sync_sidecar-<version>-py3-none-any.whl`
- `skill-sync-sidecar-<version>-source.tar.gz`
- `skill-sync-sidecar-<version>.bundle`

If a release already exists, the workflow re-uploads the assets with `--clobber`.

If GitHub CLI is preferred, login/create the repository first:

```bash
gh auth login
gh repo create commiao/skill-sync-sidecar --private --source=. --remote=origin --push
git push origin "$SKILL_SYNC_RELEASE_TAG"
```

## Versioning

Version numbers are currently duplicated in:

- `pyproject.toml`
- `setup.cfg`
- `src/skill_sync_sidecar/__init__.py`

Update all three together before tagging a release.

## Current Safety Boundary

Release packaging must not:

- write to OpenClaw skill roots
- use the official `cc-switch-sync` prefix
- include WebDAV credentials in artifacts
- include local runtime caches, snapshots, or staging outputs
