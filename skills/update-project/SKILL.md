---
name: update-project
description: Pull the template version matching the installed scaffold plugin into a scaffolded or adopted project. Migrates v0.1.x projects to the one-shape layout.
---
# Update project

1. If `git status --porcelain` prints anything, stop and ask the user to commit or stash first. Copier refuses to update a dirty tree.
2. Ask: "Run `make scaffold-ci` after updating?" A yes is the approval for the fix-until-green loop in step 7.
3. Run `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py update --dest .`. It creates the branch `scaffold-update-<YYYYMMDD-HHMM>` itself. It updates to the template version that matches the installed plugin (plugin version = template version).
   - On a v0.1.x project, it first commits one rename on that branch (`.copier-answers.yml` → `.copier-answers.scaffold.yml`). Tell the user that this is the only commit the tooling makes.
   - On a v0.1.x project, the output also has the line "sync_blocks: deferred to the v0.2.0 migration". This line is expected. It is not an error.
   - If it prints "nothing to update", tell the user and stop.
   - If it exits 2, show the message and stop. Nothing changed. There are two kinds of exit 2. The script can refuse before it creates the branch, for example: not a git repository, a detached HEAD, a dirty tree, no scaffold answers file, a project newer than the plugin, or a missing template release. The script can also roll the branch back after it created it: for example, a git hook refused the v0.1.x rename commit, or `git mv` failed.
   - If it exits 1, the update left conflicts. It lists each file and line. Go to step 4.
   - If it exits 3, copier failed (for example in a migration step). Show its output. The user is now on the `scaffold-update-<YYYYMMDD-HHMM>` branch that it names. On a v0.1.x project, that branch holds the rename commit. To leave the branch, first restore the tree with the abandon steps in step 4. Then run `git switch -` and `git branch -D scaffold-update-<YYYYMMDD-HHMM>` with the name that it printed. The rename commit goes away with the branch. On a rerun that started from an earlier `scaffold-update-*` branch, `git switch -` goes back to that earlier branch, not to main.
4. Resolve the conflicts. Find them with `git diff --name-only --diff-filter=U` and `make scaffold-guard`. The guard fails on each conflict marker that the update left.
   - For version-pin lines, propose the newer version. For other conflicts, show both sides and ask.
   - A v0.1.x update moves a file to its new path in two cases: the team edited the file, or the project has no recorded hashes. Copier has no earlier version of the moved file to merge against. So an edited owned file that moved shows conflict regions over the whole file, not a merge line by line. To resolve it, keep the team's lines, and take the scaffold's new text for the rest.
   - If step 3 printed "review these v0.1.x leftovers by hand; nothing was lost", show the listed lines. For each legacy target or reference, propose to remove it or to merge it.
   - To abandon a bad update run, first restore the tree with `git reset; git checkout .`. Then run `git clean -d -n` to preview the untracked files, and show the list to the user. The user runs `git clean -d -f` (or `-i`) personally. `git merge --abort` does not apply, because copier does not leave a merge in progress. Then the user goes back with `git switch -` and deletes the update branch with `git branch -D`. On a v0.1.x project, that branch holds the rename commit. On a rerun that started from an earlier `scaffold-update-*` branch, `git switch -` goes back to that earlier branch, not to main.
5. After every conflict is resolved, and not before: if `.claude/skills/isolated-review-personal/` exists, write it again from the updated review skill. An earlier copy takes the conflict markers with it.
   `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py personal-skill --dest .`
6. Run `make scaffold-hooks`. A new template version can change the set of hooks.
7. If the user approved it in step 2, run `make scaffold-ci` and fix until green. If not, ask which validation to run.
8. Never commit. Give the user a suggested commit message.
