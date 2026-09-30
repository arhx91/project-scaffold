---
name: adopt
description: Adopt the scaffold's core into an existing git repository. The core is the constitution, the guard, the isolated reviewer, the decision ledger and the secret scan. The team's shared files change only inside marked blocks. Use when the user asks to add or adopt the scaffold in a repository that already exists.
---
# Adopt into an existing repository

Work from the repository's top folder. The skill never commits.

1. `git status --porcelain` must print nothing, and the repository must have at least one commit. If not, stop and ask the user to commit or stash first.
2. Run `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py detect --dest .` and keep its `decisions_dir`.
3. Interview the user. Ask one question at a time:
   - `project_name`. The default is the folder name.
   - `audience`: personal or client.
   - `agent_layer`. Ask it only for audience=client. For audience=personal the answer is always yes. For audience=client, always write `agent_layer` into the answers as true or false. With no agent layer, the scaffold creates no `.claude/` and no `CLAUDE.md`, and an existing team `CLAUDE.md` stays byte-identical.
   - `claude_commits`: never, ask or allowed. If agent_layer is yes, ask it. The default is never.
   - `personal_overlay`: yes or no. If audience is client and agent_layer is yes, ask it. The default is no.
   - `decisions_dir`: propose the detected folder. If the repository keeps its decision records in a different folder, ask once for that folder.
   - Packs: this release has none for adopt. Tell the user two facts. The python pack is for new projects only, and adopting an existing Python repository is out of scope in this chapter. The dbt pack ships in v0.3.0. `packs` is `[]`. The lint, typecheck and test gates are then deliberate omissions that say so.
   - "Run `make scaffold-ci` after adopting?" Store the answer as `run_ci` (true or false). A yes is the approval for the fix-until-green loop in step 8.
4. Write the answers as one JSON object to a temp file outside the repository. The keys are `project_name`, `packs`, `audience`, `agent_layer`, `claude_commits`, `personal_overlay`, `decisions_dir` and `run_ci`. Leave out the questions that you did not ask.
5. Preview the plan: `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py adopt --answers <file> --dest . --dry-run`. It renders into a temp directory and prints the plan. It does not change the repository. The plan lists the owned files it adds, the seeds it creates or keeps, and the blocks it inserts per file and part. Show the plan and ask for approval.
   - If it exits 2, show the reason and stop. Examples: a scaffold-owned path such as `scaffold.mk` already exists, or the repository is already adopted. A v0.1.x scaffold project is also refused: use /scaffold:update-project for it. The script also refuses a shared file that it cannot add its block to. Examples: invalid YAML, a `.pre-commit-config.yaml` without a block-style `repos:` line, a `.github/dependabot.yml` without `updates:`, a `.claude/settings.json` that is not a JSON object, or a broken `scaffold:` marker. The message names the file. The user fixes the file, and you preview again.
   - If the errors name an answer, ask only that question again and preview again.
6. After approval, run `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py adopt --answers <file> --dest .`. It creates the branch `scaffold-adopt-<YYYYMMDD-HHMM>` and runs copier.
   - If it exits 2, show the message and stop. Nothing changed.
   - If it exits 3, copier failed. The branch exists, and copier can have written part of the tree. Show the message and abandon the run. First restore the tree with `git reset; git checkout .`. Then run `git clean -d -n` to preview the untracked files, and show the list to the user. The user runs `git clean -d -f` (or `-i`) personally. Then the user goes back to the previous branch with `git switch -` and deletes the adopt branch with `git branch -D`. Stop.
7. Run `make scaffold-hooks`.
8. If `run_ci` is true, run `make scaffold-ci` and fix until green. If not, ask which validation to run. The adopt does not change the team's own `make ci` or CI workflow. The team decides in its branch protection whether `scaffold-ci` becomes a required check.
9. Never commit. Give the user a suggested commit message. Tell the user which shared files changed, and that they changed only inside their `scaffold:` blocks: `Makefile`, `.gitignore`, `.pre-commit-config.yaml`, `.github/dependabot.yml` and `.github/PULL_REQUEST_TEMPLATE.md`. With the agent layer, `CLAUDE.md` also changed only inside its block, and `.claude/settings.json` got only the entries in `scripts/scaffold/settings.lines`.
10. End with: "Start your next Claude Code session inside the repository (`cd <dir> && claude`). Claude Code loads project skills such as /isolated-review from the directory where a session starts, and from its parents."
