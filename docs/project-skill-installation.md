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
