---
name: new-project
description: Start a new project from the scaffold template (constitution, gates, guard, isolated reviewer). Use when the user asks to create or scaffold a new project. For an existing repository use /scaffold:adopt.
---
# New project

1. Interview the user. Ask one question at a time:
   - `project_name`. The name must give a valid Python identifier. Use letters, digits, single spaces, hyphens and underscores. Do not start with a digit, and do not use a Python keyword. The package name is the name in lowercase, with spaces and hyphens changed to underscores.
   - `packs` (this release: python). A new project needs at least one pack. A scaffold with only the core is an adopt of an existing repository (/scaffold:adopt).
   - `audience`: personal or client.
   - `agent_layer`. Ask it only for audience=client. For audience=personal, the answer is always yes. For audience=client, always write `agent_layer` into the answers as true or false.
   - `claude_commits`: never, ask or allowed. If agent_layer is yes, ask it. The default is never.
   - `personal_overlay`: yes or no. If audience is client and agent_layer is yes, ask it. The default is no.
   - `decisions_dir`: the folder for decision records. The default is `docs/decisions`. If the user wants another folder, ask for it.
   - Python: `python_version` (default 3.12) and `observability` (none, logfire or otel). Always ask `observability`. It has no default.
   - If audience is client and observability is logfire, tell the user two facts. First, Pydantic becomes a sub-processor of the telemetry of the client. Second, the template renders an egress ADR (a decision record about data that leaves the client) in the decisions folder: `<decisions_dir>/0001-logfire-sub-processor.md`, with status "proposed". The user confirms the DPA and the data region in it.
   - Project-specific rules to record (optional). For each rule, get the rule, the reason, and how it is enforced: test(<path>), gate(make <target>), permission(<rule>) or review.
   - "Run `make scaffold-ci` after rendering?" Store the answer as `run_ci` (true or false). A yes is the approval for the fix-until-green loop in step 5.
   - Destination directory. It must be missing or empty, and its parent directory must already exist.
2. Write the answers as one JSON object to a temp file outside the destination. The keys are `project_name`, `packs`, `audience`, `agent_layer`, `claude_commits`, `personal_overlay`, `decisions_dir`, `python_version`, `observability` and `run_ci`. Leave out the questions that you did not ask. Then run:
   `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py new --answers <file> --dest <dir>`
   The script makes sure that the destination is missing or empty. Then it runs git init and the pack bootstrap. Then it runs the same adopt step as /scaffold:adopt (the collision pre-check, copier, managed blocks).
   - Without `--ref`, the script renders the template release that matches the version of the installed plugin (`v<plugin version>`). If that release does not exist yet, the script exits 2 before it creates anything. Show its message and stop.
   - The machine needs HTTPS git credentials for the repository, for example through `gh auth setup-git`.
   - To render a specific tag or an unreleased checkout, add `--ref <tag-or-HEAD>` and `--src <path>`. For audience=client, the script refuses a local `--src` (exit 2), because a local source puts the local path into `.copier-answers.scaffold.yml`.
   - If the script exits 2, show the errors that it printed. Ask again only the questions that the errors name, and run it again.
   - If the script exits 2 after `git init`, it rolled back: the destination is as it was before (missing or empty). Show its message, fix the cause, and run it again.
   - If the script prints "new rollback incomplete", it also lists the paths that it did not remove. Remove these paths by hand before you run it again.
3. Write only the files that the project owns:
   - `docs/scaffold/rules.project.md`: keep the `## Rules` and `## Deliberate omissions` headings. Add the rules from the interview under `## Rules`, each as `- **Rule.** Why. Enforced by: test(<path>) | gate(make <target>) | permission(<rule>) | review.` `scripts/scaffold/guard.py` rejects a rule without this ending.
   - `.claude/rubric.project.md`: if the agent layer is on, fill in the stub that the template rendered.
   - `docs/scaffold/slim-paths.lines` (optional): ask for low-risk paths whose code needs no mutation evidence. Offer the slim-path examples in the rendered `docs/scaffold/testing.md`. Add each path the user confirms as `<pattern>  why: <reason>`, below the comment header.
   - For client with logfire, the template already rendered the egress ADR. Point the user to it. Do not write a new one.
4. Run `make scaffold-hooks` in the new project to install the git pre-commit hooks.
5. If `run_ci` is true, run `make scaffold-ci` in the new project and fix until green. If not, ask which validation to run.
6. Never commit. Tell the user to make the initial commit now — copier refuses to update a dirty tree, and before the first commit every file counts as dirty — and hand them a suggested first commit message. The commit includes `.scaffold/guard.baseline` and `<decisions_dir>/NNNN-adopt-project-scaffold.md`, which the script wrote.
7. End with: "Start your next Claude Code session inside the project (`cd <dir> && claude`). Claude Code loads project skills such as /isolated-review from the directory where a session starts, and from its parents."
