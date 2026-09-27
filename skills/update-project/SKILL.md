---
name: update-project
description: Pull the template version matching the installed scaffold plugin into an existing scaffolded project via copier update.
---
# Update project

1. If `git status --porcelain` prints anything, stop and ask the user to commit or stash first — copier refuses to update a dirty tree.
2. Ask: "Run `make ci` after updating?" (a yes is the approval for the fix-until-green loop in step 7).
3. `git switch -c scaffold-update-$(date +%Y%m%d)`
4. `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py update --dest .` — it updates to the template version that matches the installed plugin (plugin version = template version).
   - If it exits 2, show the message it printed and stop (e.g. the project is newer than the plugin: the user updates the plugin first; or the plugin's template release does not exist yet).
   - If it prints "nothing to update", tell the user and stop.
   - Deleting the branch from step 3: only if the tree is still clean (`git status --porcelain` prints nothing) — exit 2 and "nothing to update" both happen before copier runs — switch back and delete the empty branch with `git branch -d`: `git switch - && git branch -d scaffold-update-$(date +%Y%m%d)`. For any other non-zero exit, copier may have written files: use the abandon steps in step 5 first, then delete the branch.
5. Find conflicts: `git diff --name-only --diff-filter=U` and `grep -rl '<<<<<<< before updating' .`. For version-pin lines, propose the newer version. For anything else, show both sides and ask.
   To abandon a bad update run instead, restore the tree with `git reset; git checkout .`, then run `git clean -d -n` to preview the untracked files, show the list to the user, and let the user run `git clean -d -f` (or `-i`) themselves (`git merge --abort` does not apply — copier does not leave a merge in progress).
6. Only after every conflict is resolved: if `.claude/skills/isolated-review-personal/` exists, regenerate it from the updated review skill (regenerating earlier would copy conflict markers into it):
   `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py personal-skill --dest .`
7. If approved in step 2, run `make ci` and fix until green. Otherwise ask which validation to run.
8. Never commit; hand over a suggested message.
