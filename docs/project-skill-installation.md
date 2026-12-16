# Project-private Skill installation

Project manifests must bind an absolute, existing project directory through
`project.path` (or `project_path`). The directory must contain `.git` or
`AGENTS.md`; home and filesystem roots are not project bindings.

The default local installer uses project directories for these supported tools:

| Tool | Project directory | Documentation |
| --- | --- | --- |
| Codex | `.agents/skills` | https://learn.chatgpt.com/docs/build-skills |
| Claude Code | `.claude/skills` | https://code.claude.com/docs/en/skills |
| Cursor | `.cursor/skills` | https://cursor.com/docs/context/skills |
| Qoder | `.qoder/skills` | https://docs.qoder.com/cli/Skills |

The installer may create a missing supported Skill directory within that project.
An unsupported tool remains blocked by the project scope guard. A symlink outside
the project is rejected. The canonical sidecar store continues to hold both scopes.
Portable source manifests may omit the local path; bind it before installation.

Device observation adds only existing project Skill directories declared by
packages in the canonical store. A manifest does not count as an installed tool
copy: the scanner must find actual Skill files in that directory. Explicit Agent
root restrictions remain authoritative. Registered-tool filtering still applies.

## Device-local project links

For a portable project package, keep the project ID in the shared manifest.
Enroll a **primary Git checkout** locally to use canonical links. This explicit
mode is separate from the installer above. Only the final link may leave the
checkout and it must point directly at the named directory in the configured
canonical store. No links are created by default.

From the installed release with `PYTHONPATH=src`, preview an enrollment:

```sh
python3 -m skill_sync_sidecar project-links --project-id example \
  --project-root "$HOME/work/example" --tool codex --tool cursor \
  --skill-id example-core-private --skill-id example-client-private --dry-run
```

Use `--yes` in place of `--dry-run` to apply a reviewed plan. Repeat each
selector as needed. Fixed-list enrollment requires every selected package to declare
project scope, the same project ID and all selected tools. Existing path
declarations must agree. Tool fanout must be enabled in link mode and the
tool must be installed. Existing files, unowned links, tracked paths and
redirected parent directories stop the operation. The project-local links
are excluded from Git using exact entries in a managed block in
`.git/info/exclude`. Other rules, the Git index and shared manifests stay intact.

Bindings and owned names live under `fanout/projects/<project-id>.json` in
local sidecar state, outside the shared store. A project ID binds to one
checkout per device. Use `project-links --project-id example --dry-run` to
inspect a saved binding. The daemon with `--fanout` reconciles it at startup,
after canonical changes and during periodic checks. Updates through links
are immediate. Missing links are repaired and retired packages or withdrawn
targets lose their owned links. A changed entry or edited managed block is
a conflict. Resolve it before retrying. Project results are reported separately
in the cycle's `fanout.projects` field. Tool inventory reports disk discovery,
which does not guarantee that a running editor refreshed its session.

### Discover new packages for an authorized project

To authorize a checkout once, preview the following command and then replace
`--dry-run` with `--yes` from the installed release:

```sh
python3 -m skill_sync_sidecar project-links --project-id example \
  --project-root "$HOME/work/example" --tool codex --tool cursor --discover --dry-run
```

The project may have zero published packages. For an existing fixed binding,
use `project-links --project-id example --discover --dry-run` and then
`--yes` to keep its checkout and tool permissions. No unbind is needed.
Do not combine discovery with `--skill-id`. Fixed bindings remain fixed until
explicitly converted. A new project or a different checkout requires local
authorization. A manifest alone cannot grant access to a directory or tool.

Discovery follows the published project entries in the synchronized index.
After a successful push, the daemon uses the index it just published for
that cycle. Other cycles use the downloaded snapshot. Leave discovery on
during updates and rollbacks. The standalone CLI uses the configured local
snapshot mirror. Check that the mirror is current before applying a manual
change. Each local package must match the published digest,
skill ID, project ID and any declared checkout path. Links are limited to the
intersection of the authorized tools and both target lists. Unpublished,
disabled, deprecated, deleted, mismatched or redirected packages lose their
managed links without deleting the package itself. An unreadable or incomplete
index stops discovery. A tracked or foreign entry blocks the affected project
without adopting it. Inspect `fanout.projects` in the daemon cycle for errors.

The daemon checks for index changes even when the local files are unchanged.
To stop discovery and retain the last selected skill IDs as a fixed binding,
preview `project-links --project-id example --freeze --dry-run`, then apply
with `--yes`. Freeze before downgrading to a fixed-list release. To revoke the
project entirely use `--remove`. Both operations work without the index.

To unbind or change checkout or tool permissions, preview
`project-links --project-id example --remove --dry-run`, then use `--yes`.
This removes only the recorded links, matching exclusions and local binding.
It leaves canonical packages intact. Unbind **before** rolling back to a
release without project-link support.
