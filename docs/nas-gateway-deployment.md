# NAS Gateway Deployment

## Goal

Run Skill Sync Gateway on NAS or another always-on host, so the shared dashboard no longer depends on Mac exporting static files.

Gateway is read-only:

- It reads the WebDAV canonical snapshot.
- It writes only its own runtime cache.
- It does not run sync-cycle.
- It does not upload skills.
- It does not write into tool skill roots.

## Production release entry

Use the [formal human NAS batch](release.md#formal-human-batch-nas-gateway)
for an existing deployment. The fleet-ops project manifest binds the full gate
and controlled publisher to the same human-selected main commit. The Compose
and Docker commands below describe initial setup and diagnosis; they do not
replace batch provenance, rollback preparation or post-release acceptance.

The publisher keeps the existing private environment and ownership/module
catalog untouched. Its fixed target is the established NAS Gateway and its
Compose guard rejects changes to observer configuration. Backup/probe records
and actual source/HTTP/image checks are required before marking a batch done.

## Synology Container Manager

Use the repository Dockerfile and compose example:

```text
Dockerfile
examples/docker-compose.gateway.yml
```

Required environment variables:

```bash
SKILL_SYNC_WEBDAV_URL=https://example.com/path/to/public-sync
SKILL_SYNC_WEBDAV_USER=your-webdav-user
SKILL_SYNC_WEBDAV_PASSWORD=your-webdav-password
SKILL_SYNC_GATEWAY_PREFIX=skill-sync-sidecar-dev/current-mac
SKILL_SYNC_GATEWAY_REMOTE_PEER_STATUS_MAC=mac=skill-sync-sidecar-peer-status/mac.json
SKILL_SYNC_GATEWAY_REMOTE_PEER_STATUS_OPENCLAW=oc-vps=skill-sync-sidecar-peer-status/oc-vps.json
SKILL_SYNC_GATEWAY_REMOTE_PEER_STATUS_NAS_DSH=nas-deepseek-harness=skill-sync-sidecar-peer-status/nas-deepseek-harness.json
```

The container listens on:

```text
http://<nas-ip>:8765
```

Health check:

```bash
curl -sS http://<nas-ip>:8765/healthz
curl -sS http://<nas-ip>:8765/api/overview
curl -sS http://<nas-ip>:8765/api/summary
curl -sS http://<nas-ip>:8765/api/status
```

Use `/api/overview` when you only need the current operator answer: health,
blocked count, top issue, device status, and skill/tool counts. It deliberately
omits per-skill inventories and per-tool `skill_items`.

The browser dashboard refreshes from `/api/summary`, which keeps the fields
needed for the UI workbench. Use `/api/status` when you need the complete
diagnostic JSON.

### Dashboard-only release contract

This Gateway is read-only. For an interface-only release, use
`scripts/verify-release.sh nas-dashboard-only` from a clean release worktree.
That profile permits only the dashboard template, its tests, its own
contract/documentation files, and the single Gateway URL override described below; it rejects all sync, WebDAV-write, and device
operation changes. It still requires the full test suite, package smoke test,
and post-deploy verification of the deployed commit, health endpoints, and new
dashboard HTML markers. Existing sync review items remain visible in the
dashboard but do not block this narrowly scoped release.

`/healthz` is intentionally lightweight: it reports process health and summary
cache metadata without reading WebDAV. Docker health checks should use
`/healthz`, not `/api/summary`.

`/api/summary` is stale-safe. It has a short refresh budget and returns the last
successful summary when the live WebDAV/peer-status aggregation is slow. Check
`summary_cache.state`:

- `fresh`: live or recently refreshed data.
- `stale`: returned from the last successful cache while a refresh is in flight.
- `miss`: no successful cache exists yet; inspect WebDAV and gateway logs.

Expected healthy fields:

```text
mode=gateway
health=green
dashboard.health=green
dashboard.blocked=0
summary_cache.state=fresh
```

Operator monitor:

```bash
scripts/monitor-nas-summary.sh
SKILL_SYNC_MONITOR_FAIL_ON_ALERT=1 scripts/monitor-nas-summary.sh
```

The monitor reads `/api/overview` and turns it into an operator report. Routine
review work, source-side edits, and missing optional tool reports are recorded as
`info` so external mail integrations do not repeatedly notify for normal sync
work. It should alert only on incident-like conditions: red dashboard health,
unusable summary cache, stale Mac/OpenClaw peer status, snapshot drift,
conflict/delete review, fetch failures, or abnormal canonical snapshot totals.

The Docker Compose monitor defaults to a 30 minute interval and marks active
devices stale after 2 hours. Override with `SKILL_SYNC_MONITOR_INTERVAL_SECONDS`
or `SKILL_SYNC_MONITOR_STALE_AFTER_SECONDS` only when a noisier operational
posture is intentional.

In Docker Compose, `skill-sync-monitor` runs the same check on an interval and
writes:

```text
/cache/monitor/last-report.json
/cache/monitor/last-report.txt
/cache/monitor/events.jsonl
```

Inspect it on NAS with:

```bash
docker exec skill-sync-monitor cat /cache/monitor/last-report.txt
docker logs --tail 50 skill-sync-monitor
```

## Interrupted NAS Deploy / Tailnet Unreachable

If a NAS deployment SSH session times out while Docker Compose is rebuilding or
restarting services, switch to read-only recovery checks before taking any more
action. The safe first question is whether the NAS node is reachable at all, not
whether the sidecar container is healthy.

From Mac, check all three paths:

```bash
ssh -o ConnectTimeout=10 commiao@100.123.208.32 'printf ssh-ok'
curl --noproxy '*' -sS -I --max-time 10 http://100.123.208.32:8765/
curl --noproxy '*' -sS -I --max-time 10 http://100.123.208.32:17172/portal
```

If SSH, the sidecar dashboard, and the report portal all time out, treat this as
NAS/Tailscale reachability loss, even when `tailscale status` still shows the NAS
peer as `Online` or `Active`. Tailscale metadata can be fresher than the actual
data path. Do not repeatedly run Docker Compose, do not assume the sidecar image
is bad, and do not touch OpenClaw to compensate.

Only after SSH returns should the operator finish verification or repair:

```bash
cd /volume1/docker/skill-sync-gateway
cat deployed-commit.txt
sudo -n /var/packages/ContainerManager/target/usr/bin/docker ps --format 'table {{.Names}}\t{{.Status}}' | grep skill-sync
sudo -n /var/packages/ContainerManager/target/usr/bin/docker compose --env-file .env -f examples/docker-compose.gateway.yml ps
```

From the Mac repo, the same read-only verification is wrapped as:

```bash
scripts/verify-nas-gateway-deploy.sh 9787874
```

The optional argument is the expected deployed commit. The script checks NAS SSH
reachability, `deployed-commit.txt`, gateway `/healthz`, `/api/overview`, the
dashboard HTML strings, portal reachability, and the monitor last report. It
does not run Compose and does not restart containers.

如果环境偶发 SSH 抖动，可在执行时暂时跳过/降级监控读取，避免一次性失败阻断整体校验：

```bash
SKILL_SYNC_NAS_CHECK_MONITOR=0 scripts/verify-nas-gateway-deploy.sh
SKILL_SYNC_NAS_MONITOR_REPORT_REQUIRED=0 scripts/validate-nas-sidecar.sh
```

If `deployed-commit.txt` already matches the intended commit and the containers
are healthy, finish with the normal HTTP/API checks. If the commit was written
but containers are not healthy, rerun the same Compose command once from the NAS
deployment directory and inspect logs. If the commit was not written, restart the
deploy from the archive upload step. In all cases, keep OpenClaw gateway and
OpenClaw skill services out of the NAS gateway recovery path.

Day-2 operator checks from the Mac repo:

```bash
scripts/operator-status.sh
scripts/blocked-queue.sh
scripts/ops-watch.sh
```

`operator-status.sh` is the quickest operator decision view. It prints the
overall health, snapshot, active device freshness, deferred devices such as
Windows, and the next action in a few lines.

`blocked-queue.sh` is the fastest "do I need to act?" view. It reads the NAS
gateway summary and prints the blocked approval queue with the relevant local,
remote, and base hashes when present.

`ops-watch.sh` is the wider read-only view. It checks the NAS monitor summary,
Mac launchd peer-status job, OpenClaw peer-status job, and recent local logs.
It does not run `approved-push` or mutate any skill tree.

When OpenClaw is yellow only because reviewed local skill changes are waiting
behind the pull-only writer policy, use the explicit approval runbook:

```bash
scripts/openclaw-approved-push-batch.sh skill-id-1 skill-id-2
scripts/openclaw-approved-push-batch.sh --yes skill-id-1 skill-id-2
```

Keep the first command as dry-run review. Use `--yes` only after the producer
work has settled and the queue hashes still match. See
[approved-push-runbook.md](approved-push-runbook.md) for the full checklist.

To show real device state instead of only the canonical snapshot, publish peer status JSON to WebDAV and let the gateway read it with `--remote-peer-status`.

Peer status v1 separates responsibilities:

- Device Agent scans actual local tool roots and publishes `tools[]`.
- Gateway only reads WebDAV and aggregates status.
- Dashboard shows `dashboard.tools` as canonical projection and `dashboard.device_tools` as per-device measured state.
- Devices that are not in the current rollout, such as Windows during the Mac/OpenClaw phase, appear under `dashboard.planned_devices` instead of the main device health list.

See [peer-status-v1.md](peer-status-v1.md) for the JSON contract.
See [agent-day2-runbook.md](agent-day2-runbook.md) for the operator recovery path and how to interpret canonical projection counts versus device-measured tool counts.

### NAS DeepSeek Harness observer

The compose file includes `skill-sync-nas-deepseek-harness-agent` for a local
Harness container whose `HOME` is `/data/home`. It bind-mounts
`/volume1/docker/dsh-personal/data/home` and `/volume1/docker/dsh-personal/data/dsh`
as read-only. It observes the standard Harness root `/dsh-home/.dsh/skills` and
the web-profile plugin manifest at `/dsh-data/profiles/web/package.json`. The Agent publishes
`skill-sync-sidecar-peer-status/nas-deepseek-harness.json` every five minutes.

It is observation-only: it cannot write into the Harness container, install a
skill, delete a skill, or upload skill content to WebDAV. Until Harness creates
its first skill directory, the dashboard shows `0 skills` separately from the
installed Harness plugin count. Profile plugins are not cross-tool skills and
are never added to the shared skill repository.

On Mac:

```bash
scripts/publish-mac-peer-status.sh
scripts/install-mac-peer-status-launchd.sh
scripts/publish-openclaw-peer-status.sh
scripts/install-openclaw-peer-status-launchd.sh
```

The default published paths are:

```text
skill-sync-sidecar-peer-status/mac.json
skill-sync-sidecar-peer-status/oc-vps.json
```

The NAS compose file reads those paths by default through:

```text
--remote-peer-status mac=skill-sync-sidecar-peer-status/mac.json
--remote-peer-status oc-vps=skill-sync-sidecar-peer-status/oc-vps.json
```

## Docker CLI

From the repository root:

```bash
docker build -t skill-sync-sidecar:local .

docker run -d \
  --name skill-sync-gateway \
  --restart unless-stopped \
  -p 8765:8765 \
  -e SKILL_SYNC_WEBDAV_URL="$SKILL_SYNC_WEBDAV_URL" \
  -e SKILL_SYNC_WEBDAV_USER="$SKILL_SYNC_WEBDAV_USER" \
  -e SKILL_SYNC_WEBDAV_PASSWORD="$SKILL_SYNC_WEBDAV_PASSWORD" \
  -v skill-sync-gateway-cache:/cache \
  skill-sync-sidecar:local \
  gateway \
  --remote "$SKILL_SYNC_WEBDAV_URL" \
  --prefix "${SKILL_SYNC_GATEWAY_PREFIX:-skill-sync-sidecar-dev/current-mac}" \
  --cache-dir /cache/current \
  --refresh-interval-seconds 60 \
  --host 0.0.0.0 \
  --port 8765 \
  --remote-peer-status mac=skill-sync-sidecar-peer-status/mac.json \
  --remote-peer-status oc-vps=skill-sync-sidecar-peer-status/oc-vps.json
```

## Local Docker Smoke

The Docker image and named-volume cache path were validated locally on 2026-06-28:

```text
image=skill-sync-sidecar:gateway-smoke
mode=gateway
health=green
snapshot=approved-push-20260628T090055.644720Z
total=94
blocked=0
cache=/cache/current
```

The container wrote `index.json` and `skills/` under `/cache/current` as the non-root `skill-sync` user. This validates the same cache mount used by `examples/docker-compose.gateway.yml`.

## Current Mac Validation

Mac already runs the same gateway through launchd at:

```text
http://127.0.0.1:8877
```

This validates the gateway behavior, but NAS remains the preferred always-on host.

## Current NAS Deployment

NAS deployment was completed on 2026-06-28:

```text
http://100.123.208.32:8765
```

See [nas-gateway-rollout-20260628.md](nas-gateway-rollout-20260628.md) for the root cause, deployment command, and validation record.


### Skill management tabs and metadata

The dashboard has three independent maintenance tabs: repository, current device,
and other devices. The current device is identified by the local executor, or
its latest report when the executor is unavailable. Each tab retains its own
filters during the page session; switching tabs clears selections and open row
details. Reset clears filters within the active tab. Scope, ownership, publication,
project, tool, device and sync filters share one visible card with search, sorting
and reset. Controls wrap within the same card on narrow screens. Other-device rows expose
reported paths and tool coverage without local install/publish controls.

Current-device rows distinguish repository presence from version equality:
published, unpublished, retired, and unknown. Published records with a different
local content hash are explicitly labelled as local differences. Missing hashes
are not claimed to be equal.

Management metadata is read-only. When snapshot or peer Skill records contain
these fields (directly or under `metadata`), the dashboard preserves them:

```json
{
  "ownership": "self",
  "provenance": {"repository": "https://example.com/owner/repo"},
  "projects": [{"id": "project-a", "name": "Project A", "path": "/work/project-a"}]
}
```

`ownership` accepts `self` and `third-party`. Explicit declarations take priority;
conflicting declarations remain unknown. A tool installation or repository
publication alone is not evidence of authorship. This interface does not infer
self ownership from an account name or a Skill name and does not rewrite manifests.

The local dashboard and Gateway use the same optional, version-bound private
catalog. Install identical reviewed copies on each host. The local dashboard
reads `<local-root>/../skill-ownership.json`, next to the canonical Skill root.
Keep this file outside the Skill tree. It is never included in a Skill upload.
The read-only Gateway reads the catalog at
`<cache-dir>/../skill-ownership.json` (`/cache/skill-ownership.json` with the example
Compose). Keep its authoritative copy and review evidence in a private operations
repository; never commit a personal inventory into the public source repository.
The file is optional and has this schema:

```json
{"version":1,"entries":[{"skill_id":"example","content_hash":"<64 lowercase hex characters>","ownership":"third-party","source":"Vendor suite","basis":"Reviewed installation receipt and source package","customized":false}]}
```

Each entry binds a reviewed origin to an exact inventory content hash. Unknown
versions stay unclassified until reviewed. Source records may come from installer
receipts, verified vendor packages, or tracked first-party source; common name
prefixes are not proof. Preserve third-party origin for local modifications and
set `customized` only when verified; self-authored additions in a fork need their
own evidence. The UI shows source names and a basis tooltip, respects the selected
repository/device tab, and lets explicit declarations override these inferences.
Conflicting evidence stays unknown. `dashboard.skill_inventory.ownership_catalog`
reports missing/loaded/invalid state and the matched item count; malformed catalogs
fail closed without preventing the rest of the dashboard from loading.

Back up the previous catalog (or record its absence) with the Gateway image and
source before replacing it atomically. Rollback restores both the previous image
and catalog. This display catalog never writes to WebDAV, installations, or Skill
manifests. The Mac provider does not need a release for a Gateway-only catalog.

The same private catalog may optionally contain a `modules` list for reviewed
relationships that cannot be recovered from a package name or project declaration:

```json
{"version":1,"entries":[],"modules":[{"skill_id":"example-child","content_hash":"<64 lowercase hex characters>","module_key":"reviewed:example","label":"Example module","basis":"Reviewed shared runtime and component relationship"}]}
```

These display records do not assert authorship. They leave unknown ownership,
publication, scope and installation state unchanged. Keep actual inventories and
supporting review evidence private. Each selected version must have matching
Skill ID and content hash evidence for the same module key and label. Missing,
stale or conflicting evidence leaves that item independent. Other-device and
repository copies cannot supply a local classification. Explicit project identity
wins if a reviewed display record conflicts with it; established vendor suites
retain their source-based grouping. A single-member module stays an independent
row. The catalog status also reports `module_matched_items`.

Back up and atomically restore this file together with the image on release or
rollback. A module catalog update does not distribute or edit any Skill.

Project-private records also accept `project`, `project_id`, `project_name`, and
`project_path`. If none is supplied, only a project-shaped `skills/<skill>` or
`.claude|.codex|.cursor|.agents/skills/<skill>` path can supply the enclosing project
folder; user-level tool homes are excluded. The UI shows project names and paths,
keeps projects with identical names at different paths separate, and includes an
unknown-project filter. A device name or Skill name is never used as a project.


### Gateway-specific WebDAV endpoint

`SKILL_SYNC_GATEWAY_WEBDAV_URL` optionally overrides the URL used by the read-only
Gateway. If omitted, it falls back to `SKILL_SYNC_WEBDAV_URL`. Keep the shared
variable unchanged when migrating only the Gateway: the Harness observer also
uses that shared variable. Existing username/password variables are unchanged.

After validating the approved endpoint with strict CA and hostname checks,
back up the private NAS environment file, add the Gateway-specific override,
and run Compose only for `skill-sync-gateway` with `--no-deps --no-build`.
Verify the installed image ID, configured command, actual API inventory and
protected container IDs/images/start times. Do not print the resolved Compose
configuration, which includes credentials. Use `compose config --quiet` for
validation.

The NAS dashboard release contract allows exactly this one Compose substitution.
Any other Compose change, including observer user, mounts or commands, is rejected.

### Collapsible Skill modules

The list groups related package members into expandable module cards. This
presentation is separate from Skill ownership: grouping does not infer or write
self/third-party metadata. Recognized families include aliyun/alibabacloud,
feishu/lark, gstack, claude-mem and Understand Anything (`understand` /
`understand-*`, including the `understand-anything:` plugin namespace). The
Understand Anything family appears as one collapsed code-understanding module;
similarly named unrelated Skills such as `understanding` stay independent.
An actual nested skills/<package>/<child>
installation path can identify a package even when a child such as browse or
autoplan has no package prefix. Explicit plugin:name IDs form a namespace
module. Broad purpose labels such as plan, review and task do not establish
common package ownership. Conflicting package-path evidence is left ungrouped.

Skills whose version-matched reviewed ownership source is exactly `Cursor 内置`
form a separate `Cursor 内置` module. Membership follows the existing source
verification for the current maintenance tab. Names, installation in Cursor, or
a `skills-cursor` directory alone do not establish built-in membership; stale,
conflicting or missing provenance stays ungrouped.

Version-matched reviewed sources also associate unprefixed Claude Mem and
flattened GStack members with their suites. The reviewed Anthropic source plus
membership in its official collection (`docx`, `pdf`, `mcp-builder`, and
`skill-creator`) identifies the Anthropic Skills module; a shared vendor alone
does not associate unrelated products.

Self-developed Skills can form a module when records in the selected location
explicitly declare self ownership, a single project ID and a single repository
identity together. Repository URLs normalize a trailing slash and `.git` suffix;
conflicting projects/repositories, incomplete declarations and invalid URLs do
not establish membership. Separate projects in the same repository remain
separate modules. This works independently of public/private Skill scope and
does not rewrite ownership or project metadata. Package-path evidence likewise
uses only records from the selected location, rather than another device.

A module with multiple members in the current maintenance tab starts collapsed;
independent Skills remain normal rows. Expanded children retain all existing
publication, installation, tool and read-only boundaries. Module headers count
only the displayed children and show matching/total membership when filters
hide other members. Pending review and selected-child indicators remain visible
when a module is collapsed. No module-wide install/remove action is introduced.

Search includes module names and aliases (for example feishu finds lark members,
gstack finds browse when its actual package path identifies gstack). Matching
modules open automatically. Users can close them or expand/collapse all modules;
that preference survives page refreshes of data within the same tab/search
context, independently from other tabs and searches. A browser page reload
starts a new expansion session. Search and filters retain their existing
per-tab behavior and all displayed result totals still count individual Skills.


### Skill row installation controls

Repository and current-device rows show every registered current-device tool,
including missing installations. Green checks/arrows identify installations or
links; a blue plus starts the existing single-Skill, single-tool precheck and
installation flow. Incompatible tools remain visible with their reason; target
declarations outside the registered local list appear separately and do not
count as local installations. Other-device records never imply a local install.

Single-tool installation uses an in-page INSTALL confirmation, including embedded
browsers without native prompt support. A wrong word or cancellation never sends
the installation request. Existing backend scope, permission and backup checks
still apply; project-private Skills are not installed into global tool roots.

General help and directory roots are centralized in 初始化 / 引入工具. Rows show
the Skill description once, with no 更多 disclosure. Recent operation feedback
appears directly on the row. Click a tool icon to inspect that installation's
exact path on demand.


### Skill row publication and layout

Skill rows keep their descriptions in a narrower, wrapping two-line summary;
hovering exposes the complete description. The middle column always reports the
remote repository state, including unpublished, published, local differences,
retired and unknown. Current-device rows can publish a local source or update a
differing copy through the existing helper precheck, followed by an in-page
PUBLISH confirmation showing the exact source path. Cancellation and failed
prechecks send no publish request. Device-private and other-device records never
offer publishing; an unavailable helper or missing source remains unavailable.

Current-device tools and additional target declarations appear side by side in
one wider strip. At smaller widths the strip moves below the text and uses
horizontal scrolling rather than wrapping icons. Target declarations remain
separate from actual current-device installations and do not affect coverage.
