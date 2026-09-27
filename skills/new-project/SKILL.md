---
name: new-project
description: Start a new project from the scaffold template (constitution, gates, guard, isolated reviewer). Use when the user asks to create or scaffold a new project.
---
# New project

1. Interview, one question at a time:
   - `project_name` — it must yield a valid Python identifier: letters, digits, single spaces, hyphens and underscores; not starting with a digit; not a Python keyword (the package name is the name lowercased, with spaces and hyphens turned into underscores).
   - `packs` (v1: python)
   - `audience`: personal or client
   - `agent_layer` (only if audience=client; personal means yes). For audience=client always write `agent_layer` into the answers explicitly, true or false.
   - `claude_commits`: never / ask / allowed (only if agent_layer=yes; default never)
   - `personal_overlay`: yes/no (only if audience=client and agent_layer=yes; default no)
   - Python: `python_version` (default 3.12) and `observability`: none / logfire / otel — always ask, no default. If audience=client and observability=logfire: tell the user that Pydantic becomes a sub-processor of the client's telemetry, and that the template renders an egress ADR, `docs/decisions/0001-logfire-sub-processor.md`, with status "proposed" for them to confirm the DPA and the data region.
   - Project-specific rules to record (optional): for each, the rule, why, and how it is enforced — test(<path>) / gate(make <target>) / permission(<rule>) / review.
   - "Run `make ci` after rendering?" — store the answer as `run_ci` (true/false). A yes is the approval for the fix-until-green loop in step 4.
   - Destination directory. Its parent directory must already exist.
2. Write the answers as one JSON object to a temp file outside the destination (keys: `project_name`, `packs`, `audience`, `agent_layer`, `claude_commits`, `personal_overlay`, `python_version`, `observability`, `run_ci`; leave out questions that were not asked) and run:
   `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py new --answers <file> --dest <dir>`
   Without `--ref` it renders the template release matching the installed plugin's version (`v<plugin version>`); if that release does not exist yet it exits 2 before creating anything — show its message and stop. The machine needs HTTPS git credentials for the repo (e.g. `gh auth setup-git`). To render a specific tag or an unreleased checkout, add `--ref <tag-or-HEAD>` and `--src <path>`; a local `--src` is refused (exit 2) for audience=client, because it would record the local path in `.copier-answers.yml`.
   If it exits 2, show the errors it printed and re-ask only the questions they name, then run it again.
3. Write only project-owned files:
   - `docs/rules.project.md`: keep the `## Rules` and `## Deliberate omissions` headings; add the rules agreed in the interview under `## Rules`, each as `- **Rule.** Why. Enforced by: test(<path>) | gate(make <target>) | permission(<rule>) | review.` (`scripts/guard.py` rejects a rule without it).
   - `.claude/rubric.project.md`, only if the agent layer is on: fill in the stub the template rendered.
   - For client+logfire the egress ADR is already rendered; point the user at it rather than writing one.
4. Run `make hooks` in the new project to install the git pre-commit hooks.
5. If `run_ci` is true, run `make ci` in the new project and fix until green. Otherwise ask which validation to run.
6. Never commit. Tell the user to make the initial commit now — copier refuses to update a dirty tree, and before the first commit every file counts as dirty — and hand them a suggested first commit message.
7. End with: "Start your next Claude Code session inside the project (`cd <dir> && claude`) — project skills such as /isolated-review load from the directory a session starts in (and its parents)."
