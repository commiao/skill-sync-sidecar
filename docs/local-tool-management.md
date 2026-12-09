# Current-device tools

Use **初始化 / 引入工具** in the sidebar to manage the current device's tool list.
Existing Skill directories are discovered on first use. The first list change
saves the complete selection; newly appearing directories then require explicit
introduction. The list persists across dashboard reloads and device reports.

Initialization creates the supported adapter's empty user-level Skill directory.
It does not install the AI application or any Skills. The supported writable
adapters are Codex, Claude Code, Cursor, Qoder, 豆包, WorkBuddy, and DeepSeek Harness.
The paths match the existing local install adapters. Historical cc-switch and
skillshub directories are observation-only and cannot be newly initialized.

Removing a tool from the list preserves its application, directories, existing
Skills and links. Reintroducing it makes those installations visible again.
This preference controls dashboard operations and peer observation; it does not
rewrite an independently configured automatic fanout policy.

General usage instructions and tool directory roots live in this setup page.
Skill rows’ **更多** shows the full Skill description, specific actions and recent
operation feedback. It does not repeat installation tutorials or a list of all
installation paths. Select a tool icon when its exact path is needed.

Every registered current-device tool is shown on both repository and current-device
Skill rows, even when that Skill has not been installed into it. Green checks/arrows
mark local installations; a blue plus marks an eligible installation action.
Incompatible tools remain visible with their reason on hover. Repository targets
outside the current device's registered list are shown separately as declarations;
these are not counted as local installations. Other-device records cannot make a
local icon appear installed.

Every registered tool is shown as a compact icon on current-device Skill rows;
icons wrap rather than hiding tools behind a count. Hover or focus for its name
and installation status. Clicking a missing installation uses the existing
single-tool preview and in-page INSTALL confirmation (including embedded browsers
without native prompt support). Cancelling or entering a different word does not
install anything. Clicking an installed icon opens
its paths and explicit update/remove actions. REMOVE remains required for a
Skill removal and the existing backup mechanism is retained. Actual symbolic
links are distinguished from copied installations. Project-private Skills must
be maintained in their project. Other-device icons are observation-only.

The local executor must be updated and permit local writes for changes.
GET /api/local-tools returns the catalog, selection and revision.
POST /api/local-tools/register and /remove accept a known tool_id,
expected_revision, optional initialize boolean, and REGISTER_TOOL or REMOVE_TOOL
confirmation. Arbitrary paths are rejected; stale revisions return HTTP 409.
Configuration is atomically written with mode 0600 to tool-registry.json under
the sidecar state directory; prior valid selections are kept in
tool-registry-history/. A malformed registry is reported rather than reset.
The current selection is included by publish-peer-status --managed-local-tools,
used by the Mac peer publisher.

This feature changes the local executor and device reporting as well as the
Gateway page. Release the Mac provider before the NAS page, using the full
release gate; reverse that order for rollback. A dashboard-only release is
insufficient and its exception does not apply.
