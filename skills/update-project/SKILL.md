---
name: update-project
description: Pull the template version matching the installed scaffold plugin into a scaffolded or adopted project. Migrates v0.1.x projects to the one-shape layout. Also adds the dbt pack to an existing project, and turns the dbt billed tier or dbt platform orchestration on or off. Use when the user asks to update the scaffold in a project, or to make one of these changes.
---
# Update project

1. If `git status --porcelain` prints anything, stop and ask the user to commit or stash first. Copier refuses to update a dirty tree.
2. Ask: "Run `make scaffold-ci` after updating?" A yes is the approval for the fix-until-green loop in step 12.
3. Run `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py detect --dest .`.
   - If `.copier-answers.scaffold.yml` has no `base_branch:` line and `detect` printed `"base_branch": null`, ask the user for the branch that pull requests merge into. Then add `--base-branch <name>` to step 8.
   - If the team renamed its default branch after adoption, add `--base-branch <new name>` to step 8. The flag replaces the recorded answer.
   - If the project is already at the plugin version, `--base-branch` also works. In that case, the update changes only the answers file and the files that name the branch: `scripts/scaffold/review-diff.sh`, `.github/workflows/scaffold-ci.yml`, `scaffold.mk` and `docs/scaffold/about.md`. On an older project, it is a normal update that also records the new name.
4. Offer the dbt pack. If `detect` (step 3) printed a non-null `dbt` and `packs` in `.copier-answers.scaffold.yml` has no `dbt`, use this step.
   - If step 3 needs `--base-branch`, or the script says that the answers file has no `base_branch`, run step 8 first. Offer the pack only after the user commits that update, because the add-pack run refuses a tree that is not clean.
   - Ask once: "This repository has dbt projects. Add the dbt pack now?" On no, go on with step 8.
   - On yes, run the dbt interview of the adopt skill (/scaffold:adopt, step 3, "The dbt pack"), with the same questions and pins. Print the `notes`. Show each detected value with its source for approval. Ask for each `null` value.
   - Write the answers of the pack as one JSON object to a temp file outside the repository. Use the nine dbt keys without `packs`: `dbt_projects`, `orchestration`, `engine`, `dbt_adapter`, `dbt_version`, `dbt_adapter_version`, `dbt_bouncer_version`, `sql_formatter` and `sql_formatter_version`. Under `orchestration: platform`, also add `dbt_platform_plan`, `dbt_platform_host` and `dbt_jobs_sync`.
   - Preview: `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py update --dest . --add-pack dbt --answers <file> --dry-run`. The preview prints the owned files that the pack adds, the blocks that it inserts, and the guard rebaseline. It also prints the framework files for each project (`dbt-bouncer.yml`, `.sqlfluff`, `.dbt-bouncer-baseline.json`) and the record `<decisions_dir>/NNNN-scaffold-add-pack-dbt.md`. If adopt wrote the top-level `exclude` of the scaffold, the plan also prints `edit   .pre-commit-config.yaml: the scaffold exclude gains the dbt pack's owned paths`. Show the plan and ask for approval.
   - If the preview exits 2, show the reason and stop. Examples:
     - A scaffold-owned path of the pack already exists.
     - The dbt-bouncer version is below 4.0.0.
     - The pins do not install together. The message quotes the resolver.
     - A `.dbt-bouncer-baseline.json` already exists.
   - After approval, run the same command without `--dry-run`. The script creates the branch `scaffold-update-<YYYYMMDD-HHMM>`. If an earlier run in the same minute kept that name, the script adds `-2`, `-3` and so on. Then it updates the template with the pack added to `packs`, and rebaselines `.scaffold/guard.baseline` for the pack (`# rebaselined for pack dbt`). Then it writes the framework files, runs `make scaffold-dbt-bouncer-baseline`, and writes the record.
   - The `Pre-commit exclude` line of the record names the outcome: `refreshed`, `unchanged` or `not refreshed`. On `not refreshed`, show the user the paths that the line names. The team adds them to its own `exclude` by hand.
   - If the run exits 2, nothing changed. Either the script refused the run before any change, for the same reasons as the preview. Or copier failed, and the script rolled the run back.
   - If the run exits 1, conflicts are left. Go to step 9.
   - If the run exits 3, a step after copier failed. Show the output. If the output also listed conflicts, go to step 9 and resolve them first. Then run the commands that the output printed under "the steps left", in that order. The first is `uv run --script scripts/scaffold/guard.py --rebaseline-pack dbt`, if the output lists it. The second is `make scaffold-dbt-bouncer-baseline`. The record names the same steps as not taken.
   - After the run, skip step 8: the add-pack run is this update. Tell the user to commit the new framework files and the record with the rest.
5. Turn the billed tier on. If the repository has the dbt pack and the user asks for the billed tier, use this step. With the billed tier, each pull request builds its changed models in the warehouse, BigQuery or Fabric, in its own schemas, with a CI identity.
   - The billed tier needs the `bigquery` or the `fabric` adapter. On `fabric`, it also needs engine `v1` and a `dbt_adapter_version` of 1.12.0 or later. If the recorded answers do not meet this, stop. Point the user to the FAQ "Can I use Databricks, Snowflake or Fabric?" of the dbt guide (`${CLAUDE_PLUGIN_ROOT}/docs/packs/dbt.md`).
   - Never change `dbt_adapter` or `dbt_adapter_version` to turn the billed tier on. There is one exception: the user confirms that the warehouse of the team is BigQuery or Fabric and that the recorded adapter is wrong.
   - If the billed tier is already on, the script refuses a change of `dbt_adapter`. Give the user the order of its message: run `make scaffold-dbt-cleanup` for each open pull request, turn the billed tier off, change the adapter, then turn the tier on in a second run.
   - Ask the billed questions of the adopt skill (/scaffold:adopt, step 3, "The billed tier").
   - Write the billed answers as one JSON object to a temp file outside the repository. On `bigquery` editions, there are five: `dbt_billed_tier` true, `dbt_ci_database`, `dbt_prod_targets`, `bigquery_location` and `bigquery_billing`. On `bigquery` on-demand, also add `bigquery_maximum_bytes_billed`. On `fabric`, there are five: `dbt_billed_tier` true, `dbt_ci_database`, `dbt_prod_targets`, `fabric_sql_host` and `fabric_query_timeout`. In the exception above, also add `dbt_adapter` and `dbt_adapter_version`. In this release, this run takes no other answers.
   - Preview: `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py update --dest . --answers <file> --dry-run`. The preview prints the owned files that the billed tier adds (`scaffold-dbt-warehouse.yml`, `scaffold-dbt-sweep.yml` and `scripts/scaffold/dbt_warehouse.py`) and the egress record `<decisions_dir>/NNNN-scaffold-warehouse-egress.md`. On `fabric`, it also prints the Fabric CI risk record `<decisions_dir>/NNNN-scaffold-fabric-ci-risk.md`. Show the plan and ask for approval.
   - If the preview exits 2, show the reason and stop. Examples:
     - The repository does not have the dbt pack. Add it in step 4 first.
     - The adapter is not `bigquery` or `fabric`.
     - The project is a dbt mesh.
     - An answer is not a billed answer.
     - The run changes `dbt_adapter` while the billed tier is on.
   - After approval, run the same command without `--dry-run`. The script creates the branch `scaffold-update-<YYYYMMDD-HHMM>` and updates the template with the new answers. Then it writes the egress record with the status "proposed". On `fabric`, it then writes the risk record, also with the status "proposed".
   - If the run exits 2, nothing changed. Either the script refused the run before any change, or copier failed and the script rolled the run back.
   - If the run exits 1, conflicts are left. Go to step 9.
   - If the run exits 3, the script did not write the egress record or the risk record. The branch holds the update. Show the message: it names how to leave the branch. If the run also listed conflicts, go to step 9 and resolve them first.
   - After the run, skip step 8: this run is the update. Tell the user to commit the records with the rest.
   - On `bigquery`, tell the user that the team grants the CI identity its rights and sets the repository variable `SCAFFOLD_WIF_PROVIDER`.
   - On `fabric`, tell the user what the team does, from the section "The CI identity on Fabric" of the dbt guide. The CI app gets the Contributor role on the workspace, two federated credentials, and a DENY on every warehouse of the workspace except the CI warehouse. The self-check reads only the production warehouses. The team sets the repository variables `SCAFFOLD_FABRIC_TENANT_ID` and `SCAFFOLD_FABRIC_CLIENT_ID`.
   - On `fabric`, also tell the user about the Fabric CI risk record, from the section "The Fabric CI risk record" of the dbt guide. The build waits for the decision of the team. The team sets the status to `accepted` in a reviewed pull request, and merges it into the base branch.
6. Turn the platform on. If the repository has the dbt pack and the user asks for dbt platform orchestration, use this step. With it, dbt platform runs the dbt jobs, and the repository keeps them as code in `jobs/*.yml`. In this release, the platform does not support a dbt mesh (cross-project refs).
   - If the recorded answers have `dbt_billed_tier` true, do not turn the platform on in this run. The script refuses one run that turns the billed tier off and the platform on. Give the user this order. It comes from the FAQ "How do I switch from the billed tier to the platform?" of the dbt guide (`${CLAUDE_PLUGIN_ROOT}/docs/packs/dbt.md`):
     1. Close or merge the open pull requests.
     2. Run the sweep: `gh workflow run scaffold-dbt-sweep.yml`.
     3. Turn the billed tier off. Write `{"dbt_billed_tier": false}` to a temp file outside the repository. Run the preview and the run of step 5 with it, and merge the branch. This run only turns the billed tier off. It writes no egress record, and the adapter rule of step 5 does not apply.
     4. Come back to this step.
   - Ask the platform questions of the adopt skill (/scaffold:adopt, step 3, "dbt platform orchestration").
   - Write the four platform answers as one JSON object to a temp file outside the repository. The keys are `orchestration` (`platform`), `dbt_platform_plan`, `dbt_platform_host` and `dbt_jobs_sync`.
   - Preview: `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py update --dest . --answers <file> --dry-run`. The preview prints the owned files that the platform adds (`scaffold-dbt-jobs.yml` and `scripts/scaffold/dbt_jobs.py`) and the egress record `<decisions_dir>/NNNN-scaffold-platform-egress.md`. Show the plan and ask for approval.
   - If the preview exits 2, show the reason and stop. Examples: a dbt mesh, the Starter plan with more than one dbt project, a host in the wrong form, or the billed tier still on.
   - After approval, run the same command without `--dry-run`. The script creates the branch `scaffold-update-<YYYYMMDD-HHMM>` and updates the template with the new answers. Then it writes the egress record with the status "proposed". The exit codes are those of step 5.
   - After the run, skip step 8: this run is the update. Tell the user to commit the record with the rest.
   - Tell the user what the team does in GitHub, from the section "Turn the platform on" of the dbt guide. The team adds the repository secret `DBT_API_KEY_READONLY`. With `workflow`, the team creates the environment `scaffold-dbt-jobs` and restricts it to the base branch before the first push. The team adds the branch rule before the secret `DBT_API_KEY`. GitHub creates a missing environment at the first run, with no rule, and then any branch can read its secret. Then the team adds `jobs/jobs.yml` in a pull request, and the plan comment shows the jobs that sync creates. In both sync modes, each dbt environment needs exactly one jobs source. If another repository or `jobs/` folder already syncs to the same dbt environment, ask the user which source keeps it. Two sources delete the jobs of each other at each sync.
7. Turn the platform off. If the user asks to go back from dbt platform orchestration to self-hosted, use this step.
   - Write `{"orchestration": "self-hosted"}` to a temp file outside the repository.
   - Run the preview and the run of step 6 with it. This run writes no egress record.
   - After the run, skip step 8: this run is the update.
   - Tell the user what stays and what the team does. The source is the FAQ "How do I switch from the platform back to self-hosted?" of the dbt guide (`${CLAUDE_PLUGIN_ROOT}/docs/packs/dbt.md`). The jobs stay in dbt platform, and nothing syncs them any more. The `jobs/` folders and the platform egress record stay in the repository. The team removes the platform secrets and the environment `scaffold-dbt-jobs` in GitHub.
8. Run `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py update --dest .`. The script creates the branch `scaffold-update-<YYYYMMDD-HHMM>` itself. If an earlier run in the same minute kept that name, the script adds `-2`, `-3` and so on. It updates to the template version that matches the installed plugin (plugin version = template version).
   - On a v0.1.x project, the script first commits one rename on that branch (`.copier-answers.yml` → `.copier-answers.scaffold.yml`). Tell the user that this is the only commit that the tooling makes.
   - On a v0.1.x project, the output also has the line "sync_blocks: deferred to the v0.2.0 migration". This line is expected. It is not an error.
   - If `.scaffold/guard.baseline` is missing, an update from v0.2.0 or older writes it. If the project has no adoption record, the update also writes `<decisions_dir>/NNNN-scaffold-migration-record.md` with the status "proposed". The record names the base branch, the open decision about a required check, and the leftovers of the v0.2.0 migration. Tell the user that both files are new and that they belong in the commit.
   - If the output has the line "WARNING: .scaffold/guard.baseline is ignored by git", the team must stop ignoring `.scaffold/` first.
   - If the script prints "nothing to update", tell the user and stop. If it also prints `The base branch is already <name>.`, the recorded answer is already that name.
   - If the script exits 2, show the message and stop. Nothing changed. Exit 2 has two kinds:
     - The script refused before it created the branch. Examples: not a git repository, a detached HEAD, a dirty tree, no scaffold answers file, a project newer than the plugin, or a missing template release.
       If the answers have no `base_branch` and git has no `origin/HEAD`, the script also refuses before the branch. In that case, ask for the branch, and run again with `--base-branch <name>`.
     - The script rolled the branch back after it created it. Examples: a git hook refused the v0.1.x rename commit, or `git mv` failed.
   - If the script exits 1, the update left conflicts. The script lists each file and line. Go to step 9.
   - If the script exits 3, copier or a step after copier failed (for example in a migration step). Show its output. The user is now on the `scaffold-update-<YYYYMMDD-HHMM>` branch that the output names. On a v0.1.x project, that branch holds the rename commit. To leave the branch, do these steps:
     1. Restore the tree with the abandon steps in step 9.
     2. Run `git switch -` and `git branch -D scaffold-update-<YYYYMMDD-HHMM>` with the name that the script printed. The rename commit goes away with the branch. If the run started from an earlier `scaffold-update-*` branch, `git switch -` goes back to that earlier branch, not to main.
9. Resolve the conflicts. Find them with `git diff --name-only --diff-filter=U` and `make scaffold-guard`. The guard fails on each conflict marker that the update left.
   - For version-pin lines, propose the newer version. For other conflicts, show both sides and ask.
   - A v0.1.x update moves a file to its new path in two cases: the team edited the file, or the project has no recorded hashes. Copier has no earlier version of the moved file to merge against. Thus an edited owned file that moved shows conflict regions over the whole file, not a merge line by line. To resolve it, keep the lines of the team, and take the new text of the scaffold for the rest.
   - If step 8 printed "review these v0.1.x leftovers by hand; nothing was lost", show the listed lines. For each legacy target or reference, propose to remove it or to merge it.
   - To abandon a bad update run, do these steps. `git merge --abort` does not apply, because copier does not leave a merge in progress.
     1. Restore the tree with `git reset; git checkout .`.
     2. Run `git clean -d -n` to preview the untracked files, and show the list to the user.
     3. Tell the user to run `git clean -d -f` (or `-i`) personally.
     4. Tell the user to go back with `git switch -` and to delete the update branch with `git branch -D`. On a v0.1.x project, that branch holds the rename commit. If the run started from an earlier `scaffold-update-*` branch, `git switch -` goes back to that earlier branch, not to main.
10. Wait until every conflict is resolved. Then, if `.claude/skills/isolated-review-personal/` exists, write it again from the updated review skill. An earlier copy takes the conflict markers with it.
   `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py personal-skill --dest .`
11. Run `make scaffold-hooks`. A new template version can change the set of hooks.
12. If the user approved it in step 2, run `make scaffold-ci` and fix until green. If not, ask which validation to run.
13. Never commit. Give the user a suggested commit message.
