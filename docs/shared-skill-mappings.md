# Shared skill mappings

`fanout.shared_groups` in the device's sidecar config selects skills to maintain
across several supported tool adapters. It is opt-in: without this setting,
existing canonical fanout rules and tool defaults are unchanged. A tool is a
destination, not the source of truth for another tool.

For example, merge this `fanout` section into the existing config (preserve
WebDAV and other settings):

```json
{
  "fanout": {
    "tools": {
      "doubao": {"mode": "link"},
      "workbuddy": {"mode": "link"}
    },
    "shared_groups": {
      "desktop": {
        "tools": ["doubao", "workbuddy"],
        "skills": ["worktree-clean", "lark-doc", "smart-explore"],
        "sources": [
          {"kind": "canonical"},
          {"kind": "user", "root": "~/.agents/skills"},
          {
            "kind": "plugin",
            "registry": "~/.claude/plugins/installed_plugins.json",
            "plugin": "claude-mem@thedotmack"
          }
        ],
        "extend_targets": true
      }
    }
  }
}
```

This example explicitly authorizes extending these three selected skills to
Doubao and WorkBuddy. Start with the intended skill list; there is no wildcard
or automatic import of every skill from a tool, user root, or plugin. Each
(tool, skill-directory-name) pair may belong to only one group. Source names
are directory names, which may differ from a skill's frontmatter name.

Sources are checked in the declared order; the first existing `SKILL.md` wins.
The canonical source uses the `--local-root`/configured sidecar root. User
sources read the selected directory under an explicit absolute or home-relative
root. Plugin sources use the named plugin's single **user** installation in the
registry and resolve `installPath/skills/<name>` on each run. Cached but inactive
versions and project-scoped plugin installations are not selected. Missing or
malformed plugin registrations are reported, rather than guessed from cache
version names. Other registry formats require an adapter; they are not inferred.
Sources are not uploaded, copied into the canonical library, or given new global
scope by these rules.

Explicit selection permits adding a skill without a `targets` declaration only
to the listed tools. A declared target restriction remains enforced unless
`extend_targets: true` explicitly extends it for that group. Project scope,
invalid metadata and error-level package risks (including nested skills) remain
blocked even with that flag. Source priority does not override differing content
in an existing destination directory or an unrelated manager's symlink.

## Preview, apply and inspect

```sh
python3 -m skill_sync_sidecar fanout --tool doubao --tool workbuddy --dry-run --all-items
python3 -m skill_sync_sidecar fanout --tool doubao --tool workbuddy --yes --json
python3 -m skill_sync_sidecar fanout-rollback --record /path/to/run.json --dry-run
python3 -m skill_sync_sidecar fanout-rollback --record /path/to/run.json --yes
```

The existing per-tool locks, identical-directory adoption, backups and copy
ledgers are reused. New links to external sources also have an ownership ledger
at `fanout/<tool>.links.json` in sidecar state. A plugin update can replace a
link only if its current target still matches the recorded installation.
Dangling same-name links into the retired skillshub/cc-switch roots can be
repaired for an explicitly selected skill even after the old root disappears.
Other foreign links and local edits are preserved. Source changes between
resolution and execution stop that entry before it is replaced.

Run records pin each installed link's exact target and retain old targets and
directory backups. Rollback restores entries still matching the run, and skips
subsequent user changes. Existing older run records remain supported. Only the
canonical tree receives sidecar's existing read-only protection; user and plugin
source permissions are unchanged. Missing sources, removed rules and disabled
tools do not authorize uninstalling external shared skills.

`shared_groups` in JSON plans and run records reports `aligned`, per-tool
`selected`/`aligned` counts, and `client_load: "unverified"`. A missing, disabled
or filtered-out tool prevents a full-group alignment claim. The apply command
returns exit 1 for incomplete shared groups or failed verification; a plan is
read-only and can report pending changes with exit 0. Filesystem alignment does
not prove the client has refreshed or loaded those skills. Check the application's
skill list separately.

With the existing `sync-daemon --fanout`, rule edits, selected user package
changes and active plugin versions participate in the fanout fingerprint.
They can trigger the next eligible sync cycle; periodic reconciliation also
repairs destination drift. Incomplete shared mappings are retried. Source or
mapping failures remain isolated from central synchronization. Installing a new
sidecar release and configuring the group are separate steps; changing source
code alone does not change an already running daemon.
