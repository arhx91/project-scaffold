---
name: adopt
description: Adopt the scaffold's core into an existing git repository. The core is the constitution, the guard, the isolated reviewer, the decision ledger and the secret scan. The team's shared files change only inside marked blocks. Use when the user asks to add or adopt the scaffold in a repository that already exists.
---
# Adopt into an existing repository

Work from the top folder of the repository. The skill never commits.

1. Make sure that `git status --porcelain` prints nothing and that the repository has at least one commit. If not, stop and ask the user to commit or stash first.
2. Run `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py detect --dest .`. Keep these values from its output: `decisions_dir`, `base_branch`, `formatter_hooks`, `precommit_exclude` and `dbt`.
   - The script reads `base_branch` from `origin/HEAD`. If git does not know the default branch of the remote, `base_branch` is `null`.
   - If git tracks no `dbt_project.yml`, `dbt` is `null`. Otherwise `dbt` holds the dbt answers that the script found, a `sources` entry for each version, and `notes`. A source is a team pin (for example `team uv.lock`) or `scaffold pin`.
3. Interview the user. Ask one question at a time:
   - `project_name`. The default is the folder name.
   - `audience`: personal or client.
   - `agent_layer`. Ask it only for audience=client. For audience=personal, the answer is always yes. For audience=client, always write `agent_layer` into the answers as true or false. With no agent layer, the scaffold creates no `.claude/` and no `CLAUDE.md`, and an existing team `CLAUDE.md` stays byte-identical.
   - `claude_commits`: never, ask or allowed. If agent_layer is yes, ask it. The default is never.
   - `personal_overlay`: yes or no. If audience is client and agent_layer is yes, ask it. The default is no.
   - `decisions_dir`: propose the detected folder. If the repository keeps its decision records in a different folder, ask once for that folder.
   - `base_branch`: the branch that pull requests merge into. Propose the detected branch. If `detect` printed `null`, ask for it. The reviewer, the guard ratchet and `scaffold-ci.yml` compare against this branch.
   - Existing conventions to record as rules (optional). For each rule, get the rule, the reason, and how it is enforced: test(<path>), gate(make <target>), permission(<rule>) or review. The existing gates of the team count: `gate(make lint)` works for a `lint` target in the Makefile of the team.
   - Packs. The python pack is for new projects only. This release does not adopt an existing Python repository. Without dbt, `packs` is `[]`, and the lint, typecheck and test gates are deliberate omissions that say so.
   - The dbt pack. If `detect` printed a non-null `dbt`, set `packs` to `["dbt"]` and ask the dbt questions:
     - First print each line of its `notes`. A note names a team pin that the script skipped, or an adapter choice that it cannot make.
     - Then show each detected value with its source for approval, one question at a time: `dbt_projects`, `dbt_adapter`, `dbt_version`, `dbt_adapter_version`, `dbt_bouncer_version`, `sql_formatter` and `sql_formatter_version`.
     - If a value comes from a team pin, it is the version of the team. Propose it as it is.
     - Ask for each `null` value. If several adapters are pinned and `profiles.yml` does not decide, `dbt_adapter` is `null`.
     - Ask `engine`: v1 or v2-oss. v2-oss has no postgres or fabric adapter, and it cannot resolve the cross-project refs of a mesh.
     - Ask `orchestration`. It has two choices. `self-hosted` is the default: the own CI or scheduler of the team runs the dbt jobs. With `platform`, dbt platform runs the jobs, and the repository keeps them as code in `jobs/*.yml`.
     - `dbt_version` with no team pin: run `uv pip compile` on `dbt-core` and `dbt-<adapter>` with the `require-dbt-version` range of `dbt_project.yml`. Offer the versions that it resolves.
     - `dbt_bouncer_version`: the dbt pack needs 4.0.0 or later (for baselines). The script refuses a team pin below that. The team upgrades its pin first.
     - If the team uses sqlfluff and has a `snapshots/` folder, offer to add `snapshots/` to `.sqlfluffignore`. The team owns that file. Write it only on a yes.
     - The billed tier. The billed tier builds the changed models of each pull request in the warehouse, BigQuery or Fabric. If `orchestration` is `platform`, do not ask it, and store `dbt_billed_tier` as false. In that case, the billed build runs in the own CI job of the platform. If `dbt_adapter` is not `bigquery` or `fabric`, do not ask it, and store `dbt_billed_tier` as false. On `fabric`, the billed tier needs engine `v1` and a `dbt_adapter_version` of 1.12.0 or later. If the answers do not meet this, do not ask it, and store `dbt_billed_tier` as false. Tell the user why: older dbt-fabric versions connect through ODBC, which the runner does not have, and v2-oss has no fabric adapter. Otherwise ask it once, after the other dbt questions: "Turn on the billed tier? Each pull request then builds its changed models in its own warehouse schemas." Store the answer as `dbt_billed_tier` (true or false). In this release, the billed tier does not support a dbt mesh (cross-project refs). On yes, ask one question at a time:
       - `dbt_ci_database`. On `bigquery`: the GCP project that holds the pull request datasets. On `fabric`: the CI warehouse that holds the pull request schemas. It must be in the workspace of production, and it must not be a production warehouse.
       - `dbt_prod_targets`: the production database and schema of each dbt project, as `{"<project>": {"database": "...", "schema": "..."}}`. Give one entry for each folder in `dbt_projects`. On `fabric`, the database is the production warehouse.
       - On `bigquery` only:
         - `bigquery_location`: the location of the production datasets, for example `EU` or `us-east1`.
         - `bigquery_billing`: `on-demand` or `editions`.
         - `bigquery_maximum_bytes_billed`: ask it only for `on-demand`. It is the maximum number of bytes that one CI query can bill. The default is 10000000000 (10 GB).
       - On `fabric` only:
         - `fabric_sql_host`: the SQL endpoint of the workspace, for example `abc-def.datawarehouse.fabric.microsoft.com`, without `https://`. It is the SQL connection string of a warehouse in the workspace.
         - `fabric_query_timeout`: the most seconds that one dbt statement of the CI profile can run. The default is 1200, and the maximum is 1200.
       - On `bigquery`, tell the user what the team does in the cloud project. The team grants the CI identity its rights: it reads production and writes only the pull request datasets. The team also sets the repository variable `SCAFFOLD_WIF_PROVIDER` (the keyless login provider of the CI identity).
       - On `fabric`, tell the user what the team does in Entra and in Fabric. Point to the section "The CI identity on Fabric" of the dbt guide (`${CLAUDE_PLUGIN_ROOT}/docs/packs/dbt.md`). The CI app gets the Contributor role on the workspace, two federated credentials, and a DENY on every warehouse of the workspace except the CI warehouse. The self-check reads only the production warehouses. The production deploys use another service principal. The team sets the repository variables `SCAFFOLD_FABRIC_TENANT_ID` and `SCAFFOLD_FABRIC_CLIENT_ID`.
       - On `fabric`, also tell the user about the Fabric CI risk record. The DENY stops mistakes. The record tells the team to assume that unreviewed pull request code can get past the DENY and then write to or drop production. The build waits for the decision of the team. The team sets the status of the record to `accepted` in a reviewed pull request, and merges it into the base branch. Point to the section "The Fabric CI risk record" of the dbt guide.
     - dbt platform orchestration. If `orchestration` is `platform`, ask these questions, one at a time. In this release, the platform does not support a dbt mesh (cross-project refs). For a mesh project, tell the user and propose `self-hosted`.
       - `dbt_platform_plan`: `starter` or `enterprise`. There is no default. The Developer plan has no API, so the scaffold refuses it. Starter allows one dbt project. If `dbt_projects` has more than one folder, the plan must be `enterprise`.
       - `dbt_platform_host`: the host of the access URL of the account, for example `ab123.us1.dbt.com`. There is no default. Write it in lower case, without `https://`, a path or a trailing `/`. The script refuses a `getdbt.com` host, because dbt Labs turns those URLs off on 2027-02-03.
       - `dbt_jobs_sync`: `workflow` or `manual`. The default is `manual`. `workflow` needs GitHub environments: a public repository, or GitHub Pro, Team or Enterprise. On a private repository on GitHub Free, answer `manual`.
       - Tell the user what the team does in GitHub. Point to the section "Turn the platform on" of the dbt guide (`${CLAUDE_PLUGIN_ROOT}/docs/packs/dbt.md`). The team adds the repository secret `DBT_API_KEY_READONLY`, a token with read rights only. With `workflow`, the team creates the environment `scaffold-dbt-jobs` and restricts it to the base branch before the first push. The team adds the branch rule before the secret `DBT_API_KEY` (a token with job admin rights). GitHub creates a missing environment at the first run, with no rule, and then any branch can read its secret. With `manual`, a person runs `make scaffold-dbt-jobs-sync` after each merge. The token kind depends on the plan: personal access tokens on Starter, service tokens on Enterprise. In both sync modes, each dbt environment needs exactly one jobs source. If another repository or `jobs/` folder already syncs to the same dbt environment, ask the user which source keeps it. Two sources delete the jobs of each other at each sync.
   - `exclude_owned`. If `detect` printed an empty `formatter_hooks`, do not ask it. Otherwise ask once: "Your pre-commit hooks <list> will reformat files that the scaffold owns in this repository. Each reformat becomes a conflict at the next scaffold update. Add one top-level `exclude` line to `.pre-commit-config.yaml` for those files?" The default answer is yes. If `detect` printed a `precommit_exclude`, tell the user this: the script combines the team pattern with the scaffold pattern. It never replaces the team pattern.
   - "Run `make scaffold-ci` after adopting?" Store the answer as `run_ci` (true or false). A yes is the approval for the fix-until-green loop in step 9.
4. Write the answers as one JSON object to a temp file outside the repository. Leave out the questions that you did not ask.
   - Always use these keys: `project_name`, `packs`, `audience`, `agent_layer`, `claude_commits`, `personal_overlay`, `decisions_dir`, `base_branch`, `exclude_owned` and `run_ci`.
   - With the dbt pack, add the nine dbt keys: `dbt_projects`, `orchestration`, `engine`, `dbt_adapter`, `dbt_version`, `dbt_adapter_version`, `dbt_bouncer_version`, `sql_formatter` and `sql_formatter_version`.
   - With the dbt pack, also add `dbt_billed_tier`.
  - Under the platform, also add `dbt_platform_plan`, `dbt_platform_host` and `dbt_jobs_sync`.
   - If the billed answer is yes, also add the billed answers that you asked.
5. Preview the plan: `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py adopt --answers <file> --dest . --dry-run`. The script renders into a temp directory and prints the plan. It does not change the repository. Show the plan and ask for approval. The plan lists:
   - The owned files that the script adds, the seeds that it creates or keeps, and the blocks that it inserts per file and part.
   - The framework files that the script writes after copier: `.scaffold/guard.baseline` and `<decisions_dir>/NNNN-adopt-project-scaffold.md`.
   - With the dbt pack: the guard rebaseline for the pack, and the files for each dbt project. If the project has no `dbt-bouncer.yml`, the script creates a minimal one. If a sqlfluff team has no `.sqlfluff`, the script creates a seed `.sqlfluff`. The script always creates the bouncer baseline `.dbt-bouncer-baseline.json`. A team file at these paths stays the file of the team.
   - With the billed tier: the two billed workflows (`scaffold-dbt-warehouse.yml` and `scaffold-dbt-sweep.yml`), and after the adoption record the egress record `<decisions_dir>/NNNN-scaffold-warehouse-egress.md`. On `fabric`, the plan also lists the Fabric CI risk record `<decisions_dir>/NNNN-scaffold-fabric-ci-risk.md` after the egress record.
   - Under dbt platform orchestration: the jobs workflow `scaffold-dbt-jobs.yml` and the script `scripts/scaffold/dbt_jobs.py`, and after the adoption record the platform egress record `<decisions_dir>/NNNN-scaffold-platform-egress.md`.

   If the preview exits 2, show the reason and stop. The script refuses in these cases:
   - A scaffold-owned path such as `scaffold.mk` already exists, or the repository is already adopted.
   - The project is a v0.1.x scaffold project. Use /scaffold:update-project for it.
   - An existing `.scaffold/guard.baseline`, a `.scaffold/` folder that git ignores, or an unknown base branch.
   - With the dbt pack: a `dbt_projects` folder without `dbt_project.yml`, engine v2-oss with a mesh project, a dbt-bouncer version below 4.0.0, or an existing `.dbt-bouncer-baseline.json`.
   - With the dbt pack: the billed tier or the platform in a dbt mesh.
   - With the dbt pack: the Starter plan with more than one dbt project.
   - With the dbt pack: a platform host in the wrong form or on `getdbt.com`.
   - With the dbt pack: a `.scaffold/dbt/` folder that git does not ignore.
   - With the dbt pack: pins that do not install together (`the dbt pins do not install`, with the resolver output). Propose versions that install together, and preview again.
   - A shared file that the script cannot add its block to. Examples are invalid YAML, a `.pre-commit-config.yaml` without a block-style `repos:` line, a `.github/dependabot.yml` without `updates:`, or a broken `scaffold:` marker. With the agent layer on, another example is a `.claude/settings.json` that is not valid JSON or not an object with list-valued permissions. The message names the file. The user fixes the file, and you preview again.

   If the errors name an answer, ask only that question again and preview again.
6. After approval, run `uv run --script ${CLAUDE_PLUGIN_ROOT}/scripts/scaffold.py adopt --answers <file> --dest .`. The script creates the branch `scaffold-adopt-<YYYYMMDD-HHMM>` and runs copier. If an earlier run in the same minute kept that name, the script adds `-2`, `-3` and so on.
   - If the script exits 2, show the message and stop. Nothing changed.
   - If the script exits 3, copier or a step after copier failed.
     - With the dbt pack, a failed `make scaffold-dbt-bouncer-baseline` (no network, a parse error) also exits 3. The adoption record then says `Bouncer baselines: not taken`. Show the make output. After the fix, the user can run `make scaffold-dbt-bouncer-baseline` on the branch instead of abandoning it. With several dbt projects, the user first deletes each `.dbt-bouncer-baseline.json` that the failed run wrote. Without the baselines, CI fails until they are committed.
     - For any other exit 3, the branch exists, and copier can have written part of the tree. Show the message and abandon the run with these steps, then stop:
       1. Restore the tree with `git reset; git checkout .`.
       2. Run `git clean -d -n` to preview the untracked files, and show the list to the user.
       3. Tell the user to run `git clean -d -f` (or `-i`) personally.
       4. Tell the user to go back to the previous branch with `git switch -` and to delete the adopt branch with `git branch -D`.
7. Show the user the files that the script wrote. If the interview gave rules, add them under `## Rules` in `docs/scaffold/rules.project.md`. The script writes these files:
   - `.scaffold/guard.baseline`. The baseline records each bare suppression that exists today: the debt that the scaffold accepts on adoption day. When that debt grows, `make scaffold-guard` fails. `make scaffold-guard-prune` removes debt that the team fixed.
   - `<decisions_dir>/NNNN-adopt-project-scaffold.md`, the adoption record, with the status "proposed". It lists the open team decision: whether `scaffold-ci` becomes a required status check.
   - With the dbt pack, the script first moves the `.sql` debt to the rules of the pack (`# rebaselined for pack dbt` in the guard baseline). Then it writes the dbt framework files and runs `make scaffold-dbt-bouncer-baseline`. The adoption record lists the dbt projects, the engine and the adapter. It lists each tool version with its source (a team pin, the scaffold pin, or `answer`). It also lists the baselined failures per project.
   - With the billed tier, the adoption record also has a `Billed tier: on` line and a second open decision: whether `scaffold-dbt-warehouse` becomes a required status check. The script then writes the egress record `<decisions_dir>/NNNN-scaffold-warehouse-egress.md` with the status "proposed". It names the pull request schemas, the cost rule and the data paths that the team checks.
   - With the billed tier on `fabric`, the adoption record has a third open decision: whether the team accepts the Fabric CI risk. After the egress record, the script writes the Fabric CI risk record `<decisions_dir>/NNNN-scaffold-fabric-ci-risk.md` with the status "proposed". The build waits until the record has the status `accepted` on the base branch.
   - Under dbt platform orchestration, the adoption record has an `Orchestration: dbt platform` line. The script then writes the platform egress record `<decisions_dir>/NNNN-scaffold-platform-egress.md` with the status "proposed". It names the plan token, the sync token and the open decisions.
8. Run `make scaffold-hooks`.
9. If `run_ci` is true, run `make scaffold-ci` and fix until green. If not, ask which validation to run. The adopt does not change the own `make ci` or CI workflow of the team. The team decides in its branch protection whether `scaffold-ci` becomes a required check.
10. Never commit. Give the user a suggested commit message, and tell the user these facts:
    - Commit `.scaffold/guard.baseline` and the adoption record with the rest. Without the committed baseline, each pull request fails the ratchet.
    - With the billed tier or the platform, the egress record goes in the same commit. On `fabric`, the risk record goes in it too.
    - With the dbt pack, the commit also holds each `.dbt-bouncer-baseline.json` and the new `dbt-bouncer.yml` and `.sqlfluff` files.
    - These shared files changed only inside their `scaffold:` blocks: `Makefile`, `.gitignore`, `.pre-commit-config.yaml`, `.github/dependabot.yml` and `.github/PULL_REQUEST_TEMPLATE.md`.
    - With the agent layer, `CLAUDE.md` also changed only inside its block, and `.claude/settings.json` got only the entries in `scripts/scaffold/settings.lines`.
    - The one exception is the approved top-level `exclude` line in `.pre-commit-config.yaml`. Tell the user the result that the adoption record names. On `manual`, the script did not change that file. Show the user the instruction that the script printed: the line to add, the combined line that replaces the line of the team, or how to merge the two patterns.
11. End with: "Start your next Claude Code session inside the repository (`cd <dir> && claude`). Claude Code loads project skills such as /isolated-review from the directory where a session starts, and from its parents."
