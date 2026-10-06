# dbt pack

The dbt pack adds four free gates to an existing dbt repository: lint, typecheck, test and audit. In this release you add it with `/scaffold:adopt`, or later with `/scaffold:update-project`. A new dbt project is not supported yet.

## What the pack checks

Free means no warehouse, no credentials, no platform account and no cost. It does not mean offline. The first run needs network for the tool installs and for `dbt deps`. The free gates still need no warehouse. The pack also has a billed tier. It is new in v0.4.0, and it is optional. See [The billed tier](#the-billed-tier).

The pack uses these tools:

- dbt-core with your adapter package (`engine: v1`), or dbt-oss (`engine: v2-oss`), for `dbt parse` and `dbt deps`.
- dbt-bouncer for the team's conventions, with a baseline per dbt project.
- sqlfmt or sqlfluff for the SQL style, the one that your team already uses.
- dbt-loom on v1, to resolve the cross-project refs of a dbt Mesh project.

Every tool runs through `uvx` with an exact version. The versions are in `scripts/scaffold/dbt.yml`, which copier renders from the answers. The pack adds nothing to your Python environment, your `pyproject.toml` or your requirements files.

Five facts about every gate:

- A gate runs once for each folder in `dbt_projects`. It runs an upstream project before its downstream project, in the order of each `dependencies.yml`.
- Each error starts with `scaffold-dbt-<gate>:`, and most errors name the project. A tool failure adds the last lines of the tool output.
- `dbt parse` reads a generated profile, `.scaffold/dbt/profiles.yml`. The gate writes it on every run, with one placeholder output for each `profile:` name in your projects. dbt parse never connects to the warehouse. Git ignores `.scaffold/dbt/`.
- Every dbt command runs with `DBT_SEND_ANONYMOUS_USAGE_STATS=false`, so dbt sends no usage statistics.
- The pack never edits `dbt_project.yml`, `packages.yml`, `dependencies.yml`, `profiles.yml`, or a team `.sqlfluff` or `dbt-bouncer.yml`.

## Targets

`scaffold.mk` adds each gate to the matching `SCAFFOLD_*_TARGETS` list, so `make scaffold-ci` runs them all.

| Target | What it does |
|---|---|
| `scaffold-dbt-lint` | sqlfmt or sqlfluff on the changed `.sql` files. |
| `scaffold-dbt-typecheck` | In each project: `dbt deps` for new or changed packages, then `dbt parse`. |
| `scaffold-dbt-test` | `dbt parse`, then dbt-bouncer against the project's baseline, then the baseline ratchet. |
| `scaffold-dbt-audit` | `package-lock.yml` matches the declared packages. |
| `scaffold-dbt-bouncer-baseline` | Writes `.dbt-bouncer-baseline.json` in each project, once. Adopt runs it for you. |

Each gate first counts its input files and fails at zero. The lint gate prints `sql: N files`. The typecheck and audit gates print `dbt-projects: N files`, and the test gate prints `dbt-models: N files`.

## What each gate proves

### scaffold-dbt-typecheck

For each project with declared packages, the gate first checks the lock. `package-lock.yml` must exist, git must track it, and it must have no uncommitted changes. If `dbt_packages/` is missing or its key changed, the gate runs `dbt deps`. The key is a hash of the engine, the dbt version, the lock, `packages.yml` and `dependencies.yml`. The gate writes it to `dbt_packages/.scaffold-deps-key` after a good install. `dbt deps` silently rewrites a stale lock, so the gate checks the lock again after the install. Then it runs `dbt parse`.

A Mesh project on v1 resolves its upstream projects through dbt-loom. The gate reads `dbt_loom.config.yml` in the project folder. A relative manifest path in that file starts from the project folder. Without the file, the gate fails with `depends on project <name> but has no dbt_loom.config.yml (the mesh resolver)`.

- Proves: the YAML and the Jinja are valid, every `ref` and `source` resolves, and the upstream projects of a Mesh project resolve. It also proves that `dbt deps` does not change the lock.
- Does not prove: columns, data types, SQL that the warehouse accepts, or rows.

A `ref` that does not resolve gives `which was not found` on v1 and `DependencyNotFound` on v2-oss.

On success, the gate prints one line per project with the tools it parsed with, for example `scaffold-dbt-typecheck: .: dbt parse passed (dbt-core 1.12.5, dbt-duckdb 1.11.0)`.

### scaffold-dbt-lint

The gate checks only the `.sql` files that changed against the base branch. A file that the change deletes is not checked. The gate prints `scaffold-dbt-lint: <project>: <formatter>: N changed of M files`. At zero files (M), it fails. At zero changed files (N), it passes, so a change without SQL passes.

- For a sqlfmt team, the gate runs `sqlfmt --check --diff`. A failure prints `failed formatting check.` and the diff. sqlfmt also formats the code inside Jinja tags, so it can change `'a'` to `"a"` inside `{{ }}`.
- For a sqlfluff team, the gate runs `sqlfluff lint --templater jinja --ignore templating`. A failure names the rule code, for example `LT01`. Files that the project's `.sqlfluffignore` lists are not counted and not checked.

Two facts apply to a sqlfluff team:

- The gate always uses the jinja templater. A team setting `templater = dbt` does not apply to the gate, because the dbt templater needs a warehouse connection. The gate ignores templating errors itself. Your `.sqlfluff` keeps its templater.
- If no sqlfluff configuration applies to the project, the gate passes `--dialect` from the adapter. Adopt writes the seed `.sqlfluff` by the same rule. sqlfluff reads its configuration from these files: `.sqlfluff`, `pyproject.toml` with a `[tool.sqlfluff` section, and `setup.cfg`, `tox.ini` or `pep8.ini` with a `[sqlfluff` section. It looks in the project folder and in each parent folder up to the repository root. If one of these files exists there, the team's own dialect applies.

The adapter gives these dialects: bigquery, snowflake, databricks, postgres and duckdb keep their names, and fabric becomes `tsql`.

Adopt and add-pack write the seed `.sqlfluff` once. After that day, the file is your team's file. If you change `dbt_adapter` later with an update, the gate keeps the dialect of that file. Change the `dialect` line in `.sqlfluff` yourself, in the same commit.

- Proves: the style and the syntax of the SQL that you changed. This includes singular tests and `analyses/`, because they are `.sql` files too.
- Does not prove: unchanged files, what the SQL means, or package-macro calls under sqlfluff (see the FAQ).

For a sqlfluff team, `make scaffold-hooks` also installs the pre-commit hook `scaffold-dbt-lint`. It runs the same check on the staged `.sql` files, with the same pinned sqlfluff. A sqlfmt team keeps its own sqlfmt hook, and the pack adds none.

### scaffold-dbt-test

For each project, the gate runs `dbt parse`, because dbt-bouncer reads the manifest that parse writes. Then it runs `dbt-bouncer run --config-file dbt-bouncer.yml --baseline .dbt-bouncer-baseline.json` in the project folder. A failure that the baseline lists does not fail the gate. A new failure does: `dbt-bouncer found failures beyond .dbt-bouncer-baseline.json`.

Then the gate runs the ratchet on the baseline file. The ratchet compares the number of baselined failures with the base branch. If the number grows, the gate fails with `grew from <was> to <now> baselined bouncer failures`. The fix is the new failure, not a new baseline.

- Proves: the team's conventions in `dbt-bouncer.yml` hold for every new model and change, and the baseline does not grow. The minimal `dbt-bouncer.yml` that adopt writes checks that every model has a description (`check_model_description_populated`).
- Does not prove: that the dbt tests pass, that the data is correct, or that the team fixes the baselined debt.

### scaffold-dbt-audit

For each project with declared packages, the gate checks that `package-lock.yml` exists and is committed. Then it runs `dbt deps --lock`. If that command changes the lock, the lock is stale, and the gate fails. A project without packages prints `no packages declared; lock check skipped`.

- Proves: the lock is consistent with `packages.yml` and `dependencies.yml`.
- Does not prove: that a lock body that someone edited by hand is correct, because the hash covers the package specifications only. It also does not prove that the packages are safe or maintained.

### The SQL suppression rule

The pack replaces the core suppression rule for `.sql` files. sqlfluff accepts only a bare `-- noqa`, rule codes, rule names, globs, comma lists and `disable=` or `enable=`. Text after these forms turns the suppression off. So the reason goes in a block comment before the `-- noqa`:

```sql
select a  from t  /* why: vendor view keeps the column order  until: view v2 (issue #12) */ -- noqa: LT01
```

`make scaffold-guard` fails on these lines:

| Line | Message |
|---|---|
| `-- noqa: LT01 why: x until: y` | `this noqa suppresses nothing: sqlfluff ignores a noqa followed by other text; put why: and until: in a block comment before it` |
| `-- noqa: LT01` without the block comment | `a SQL suppression needs /* why: ... until: ... */ before the -- noqa` |
| `{# noqa #}` | `Jinja comments do not suppress: use /* why: ... until: ... */ -- noqa: <code>` |

A `-- noqa: enable=...` line needs no reason.

## Questions the pack asks

| Question | What it decides |
|---|---|
| `dbt_projects` | The dbt project folders, relative to the repository root. `.` is the root. |
| `orchestration` | Who runs the dbt jobs. This release has one choice: `self-hosted`. dbt platform jobs ship in v0.4.2. |
| `engine` | `v1` (dbt-core with an adapter package) or `v2-oss` (dbt-oss). v2-oss has no postgres or fabric adapter, and it cannot resolve the cross-project refs of a Mesh project. |
| `dbt_adapter` | bigquery, snowflake, databricks, postgres, fabric or duckdb. |
| `dbt_version` | The exact dbt version: 1.x on v1, 2.x on v2-oss. |
| `dbt_adapter_version` | The exact adapter version. Empty on v2-oss. |
| `dbt_bouncer_version` | The exact dbt-bouncer version. It must be 4.0.0 or later. |
| `sql_formatter` | `sqlfmt` or `sqlfluff`. |
| `sql_formatter_version` | The exact version of that formatter. |

The billed tier adds six questions. See [The answers of the billed tier](#the-answers-of-the-billed-tier).

## Adopt with the dbt pack

When git tracks a `dbt_project.yml`, `/scaffold:adopt` proposes the dbt pack. The skill shows each detected value with its source and asks you to approve it. It asks for each value that it did not detect. Then it shows the plan.

The real run does these steps on the adopt branch:

1. Copier renders the core and the pack.
2. The script writes `.scaffold/guard.baseline` and moves the existing `.sql` suppressions to the pack's rules. The baseline gets the line `# rebaselined for pack dbt`.
3. For each project without them, the script writes a minimal `dbt-bouncer.yml`. If the team uses sqlfluff and no sqlfluff configuration applies to the project yet, it also writes `.sqlfluff`.
4. The script runs `make scaffold-dbt-bouncer-baseline`. It writes `.dbt-bouncer-baseline.json` in each project.
5. The script writes the adoption record.

The files of steps 3 and 4 are framework files. The script writes them once, and from then on the team owns them. Commit them all with the adoption.

If step 4 fails, for example without network, adopt exits with code 3. The record then says `Bouncer baselines: not taken`. Fix the cause. In a repository with several projects, first delete each `.dbt-bouncer-baseline.json` that the failed run wrote. Then run `make scaffold-dbt-bouncer-baseline` on the same branch. Until the baselines are committed, CI fails.

Adopt refuses the dbt pack before any change in these cases:

- `dbt_projects lists <folder>, but <folder>/dbt_project.yml does not exist`
- `engine v2-oss has no <adapter> adapter`, for postgres and fabric.
- `engine v2-oss cannot resolve cross-project refs`, for a `dependencies.yml` that lists projects.
- `dbt-bouncer <version> has no baseline support; the dbt pack needs 4.0.0 or later. Upgrade the team's pin, then run the command again`
- `<folder>/.dbt-bouncer-baseline.json already exists: the dbt pack takes each bouncer baseline once`
- `git would not ignore .scaffold/dbt/ after the render`. The cause is a rule in `.gitignore` or `.scaffold/.gitignore` that un-ignores it.
- `the dbt pins do not install: <command> failed (exit <code>):`, then the last lines of the resolver output, then `Pick versions that install together, then run the command again`.

The last check needs network. Before any write, adopt runs `uvx` with `--version` for each pinned tool: dbt with the adapter (or dbt-oss), dbt-bouncer and the SQL formatter. A version that does not exist fails. A pair that cannot install together also fails, for example dbt-core 1.12.5 with dbt-databricks 1.12.0. The `--dry-run` runs the same check.

## Add the pack to an adopted repository

A repository that you adopted without the dbt pack can get it later. If `detect` finds dbt projects and the answers have no `dbt`, `/scaffold:update-project` offers the pack. It asks the same questions as adopt. The script is `scaffold.py update --dest . --add-pack dbt --answers <file>`, and `--dry-run` prints the plan.

The run creates the branch `scaffold-update-<YYYYMMDD-HHMM>`. (If an earlier run in the same minute kept that name, the run adds `-2`, `-3` and so on.) Copier updates the template with `dbt` added to `packs`. Then the script moves the `.sql` suppressions in `.scaffold/guard.baseline` to the pack's rules, and does steps 3 and 4 of adopt. Last, it writes the record `<decisions_dir>/NNNN-scaffold-add-pack-dbt.md`. add-pack also refuses what adopt refuses for dbt, including the pin check. It also refuses a dirty tree and a repository that is not adopted. It refuses a repository that already has the pack, and a project on a newer template than the plugin.

Add the pack in a change that does nothing else. The guard ratchet accepts the move of the `.sql` suppressions in the change that adds the pack. So in that one change, new `-- noqa` debt in `.sql` files can also pass.

If adopt wrote the scaffold's pre-commit `exclude`, add-pack adds the pack's owned paths to it, for example `.github/workflows/scaffold-dbt-deps.yml`. Your own alternatives in that line stay. The record names the outcome.

If the repository has no scaffold `exclude`, add-pack makes no edit. Two causes are possible. The team declined the line at adopt. Or the team changed the line, and add-pack does not find the adopt-day pattern in it. Then the record says `not refreshed` and lists the paths. Add these paths to your own `exclude` by hand.

If you added the pack with v0.3.0, your `exclude` does not hold `.github/workflows/scaffold-dbt-deps.yml`. A plain update does not add it (decision 0007-3). Add this path to the `exclude` by hand.

If a step after copier fails, the script exits with code 3. It prints the commands that are left, in order. The record names the same steps as not taken.

## Team pins first

The gates run the team's own versions, not the scaffold's. Adopt detects each version from the team's files, in this order:

| Tool | Sources, first match wins |
|---|---|
| dbt-core and the adapter | `uv.lock`, `poetry.lock`, an exact `==` line in `requirements*.txt`. For dbt-core, then a `require-dbt-version` that names one exact version. Else the skill asks. |
| SQL formatter | The `rev` of the team's pre-commit hook (`sqlfmt`, `sqlfluff-lint` or `sqlfluff-fix`). Then the two locks and `requirements*.txt`. Then the scaffold pin. |
| dbt-bouncer | The `rev` of the team's pre-commit hook `dbt-bouncer`. Then the two locks and `requirements*.txt`. Then the scaffold pin. |

If the team has a pre-commit hook `sqlfmt`, or pins `shandy-sqlfmt` in a lock or in `requirements*.txt`, the formatter is sqlfmt. Else it is sqlfluff. A pre-commit hook rev counts first, because that hook runs the team's version. A team that pins dbt-bouncer below 4.0.0 only in its hook is refused, as with a lock.

When one adapter is pinned, it is the adapter. When several adapters are pinned, the `type:` of a committed `profiles.yml` decides. A pin that is not an exact `X.Y.Z` is skipped, and the skill prints a note for it.

The scaffold pins are dbt-core 1.12.5, dbt-oss 2.0.5, dbt-bouncer 4.0.0, sqlfluff 4.3.0, sqlfmt 0.28.2 and dbt-loom 0.9.6.

## The adoption record

The adoption record, or the add-pack record, names the dbt setup:

- the dbt projects, the engine and the adapter
- each tool version with its source, for example `team uv.lock`, `scaffold pin` or `answer`
- the number of baselined failures in each bouncer baseline
- with the billed tier, one line such as `Billed tier: on (BigQuery, on-demand, maximum_bytes_billed 10000000000)`, and one open decision: whether `scaffold-dbt-warehouse` becomes a required status check

The source `answer` means that the value came from you, not from a detected source.

## Packages and the weekly upgrade

Dependabot and Renovate have no dbt ecosystem. So the pack adds the workflow `.github/workflows/scaffold-dbt-deps.yml`. Once a week, it runs `dbt deps --upgrade` in each project that declares packages, with your exact dbt version. The workflow has two outputs:

- A pull request from the branch `scaffold/dbt-deps`, when a `package-lock.yml` changed. dbt changes the lock only inside the versions that `packages.yml` allows. Each run rewrites that branch, so do not push your own commits to it.
- One issue with the title "scaffold-dbt-deps: newer dbt package releases need a packages.yml change". It lists each package whose newer release your `packages.yml` blocks: an exact pin, or a range with a cap below the latest release. `dbt deps --upgrade` cannot take these releases. Change the version in `packages.yml` by hand, then run `dbt deps` and commit the lock. The workflow rewrites the list every week and closes the issue when the list is empty.

The workflow needs two repository settings: "Allow GitHub Actions to create and approve pull requests", and Issues turned on. If Issues are off, the issue step fails after the pull request step, so the lock pull request still opens. The workflow opens the pull request with `GITHUB_TOKEN`. GitHub then starts the CI checks of that pull request only after a maintainer approves the run.

In CI, `scaffold-ci.yml` caches each project's `dbt_packages/`. The cache key holds the dbt version and a hash of `package-lock.yml`, `packages.yml` and `dependencies.yml`.

## The billed tier

The billed tier is optional, and it is off by default. When you turn it on, each pull request builds its changed models in BigQuery, in the pull request's own schemas. BigQuery bills these builds to your CI project. In this release, the billed tier supports BigQuery only. DuckDB serves the scaffold's own tests. The decisions behind the billed tier are in [decision 0008](../decisions/0008-v0.4.0-billed-tier.md).

The billed tier adds these parts:

- The workflow `.github/workflows/scaffold-dbt-warehouse.yml`. It builds each pull request. When the pull request closes, it drops the pull request's schemas.
- The workflow `.github/workflows/scaffold-dbt-sweep.yml`. Each night, it drops the schemas of closed pull requests.
- The free gate `scaffold-dbt-guard`. It is part of `make scaffold-ci`.
- The script `scripts/scaffold/dbt_warehouse.py`, and three rules in the constitution.
- The warehouse egress record `<decisions_dir>/NNNN-scaffold-warehouse-egress.md`.

### The pull request's schemas

The CI schema of a project is `<production schema>_pr_<number>`, in the CI database (`dbt_ci_database`). For example, the production schema `analytics` and pull request 7 give `analytics_pr_7`. Under dbt's default `generate_schema_name`, a custom schema `finance` becomes `analytics_pr_7_finance`. Each schema that is `analytics_pr_7` or starts with `analytics_pr_7_` belongs to pull request 7. The schema `analytics_pr_70` belongs to pull request 70. Cleanup and the sweep match the names exactly, so they never drop the schemas of another pull request.

### What the billed tier proves

The build runs these steps for each dbt project, in the order of each `dependencies.yml`:

1. The cost limit. On on-demand billing, the CI profile must set `maximum_bytes_billed`. Without it, the project fails before any dbt command.
2. The production state. The build checks out the merge base with the base branch in a git worktree. It parses each project there against the production target. No artifact storage is necessary.
3. The selection. `dbt ls --select state:modified+` selects the changed nodes and their children. A project that does not exist on the base branch selects every node.
4. The relation guard. Each selected relation must land in the pull request's schemas.
5. The production check. Each parent outside the selection must exist in production. A missing parent fails with `production relation <name> does not exist: deploy the base branch first (the build defers to production)`.
6. The clone, on engine v1 only. `dbt clone` copies the selected incremental models that production already has.
7. The build. `dbt build --select state:modified+ --defer --favor-state` builds and tests the selection. A project that is new on the branch builds every node without `--defer`. The workflow log shows dbt's output of the clone and the build.
8. The presence check. Each table, incremental model, snapshot and seed in the selection must have rows. On BigQuery, the check reads the row count from the table metadata, so it runs no query.

- Proves: each changed model and each model downstream of it builds against the production state. Its dbt tests pass. Each relation lands only in the pull request's schemas, and a built table is not empty.
- Does not prove: the run time or the cost of the production run at full data volume. It also does not prove the result on another adapter, or the models that the change does not select.

A pull request that changes no model and no test passes. The build then prints `scaffold-dbt-build: <project>: nothing modified`, and it sends no query. A pull request that changes only tests or unit tests runs them against production, with `--defer --favor-state`. The build then prints `scaffold-dbt-build: <project>: no model changed: running <n> changed test(s) against production`, and it builds no model. A failed step in the build of one project stops that project, and the other projects still build. Some failures come before the projects, and they stop the whole run. These are the parse of the production state, the mesh refusal and the connection to the warehouse.

### The answers of the billed tier

| Question | What it decides |
|---|---|
| `dbt_billed_tier` | `true` turns the billed tier on. The default is `false`. |
| `dbt_ci_database` | The GCP project that holds the pull request datasets. |
| `dbt_prod_targets` | The production database and schema of each dbt project, as `{project: {database: ..., schema: ...}}`. The build defers to them. |
| `bigquery_location` | The location of the production datasets, for example `EU` or `us-east1`. The pull request datasets use it too. |
| `bigquery_billing` | `on-demand` or `editions`. On on-demand, the CI profile caps the bytes of each query. On editions, your reservation caps the cost, and the cost rule is enforced by review. |
| `bigquery_maximum_bytes_billed` | On on-demand only: the most bytes that one CI query can bill. The default is 10 GB. A larger query fails. |

Here is a file with the six answers, for one dbt project at the repository root:

```json
{
  "dbt_billed_tier": true,
  "dbt_ci_database": "acme-ci",
  "dbt_prod_targets": {".": {"database": "acme-prod", "schema": "analytics"}},
  "bigquery_location": "EU",
  "bigquery_billing": "on-demand",
  "bigquery_maximum_bytes_billed": 10000000000
}
```

### The CI identity

The workflow logs in to Google Cloud without a stored key. GitHub gives the job a short-lived token, and Google's workload identity federation exchanges it for access to BigQuery. The scaffold cannot grant or check these rights from the repository. Your team grants them in Google Cloud. These steps follow the README of `google-github-actions/auth`. The release check of v0.4.0 ran them on a sandbox project. v0.4.1 fixed what it found (decision 0009).

1. Create a separate GCP project for CI. This is recommended, because the CI cost and the pull request datasets then stay apart from production. Put its name in `dbt_ci_database`. The nightly sweep of a repository works on the whole CI project. So give each repository its own CI project, or its own production schema names.
2. Enable the Security Token Service API (`sts.googleapis.com`) in the project that holds the pool. Keyless login needs it.
3. Create a workload identity pool and a provider for GitHub Actions. Map the GitHub claim `repository` to the attribute `attribute.repository`.
4. Give the provider an attribute condition that admits only your repository, for example `assertion.repository == '<owner>/<repo>'`. Without this condition, any GitHub repository can use the pool.
5. Grant the role BigQuery User on the CI project to the `principalSet` of your repository in that pool.
6. Grant the role BigQuery Data Viewer on each production dataset to the same `principalSet`. Add it to the dataset's access list as a READER entry with `iamMember: <principalSet>`. For example, save the list with `bq show --format=prettyjson`, edit its `access` list, and apply it with `bq update --source <file> <project>:<dataset>`. `bq add-iam-policy-binding` on a dataset can fail with `This feature requires allowlisting`.
7. Set the repository variable `SCAFFOLD_WIF_PROVIDER` to the full name of the provider. The form is `projects/<number>/locations/global/workloadIdentityPools/<pool>/providers/<provider>`.

The build makes the `principalSet` an OWNER of each pull request dataset. The nightly sweep runs as another member of the same set, so it can drop the dataset. No grant is necessary for this. The workflow passes `SCAFFOLD_WIF_PROVIDER` to the build, and the build makes the `principalSet` from it and from the repository name. A value in another form stops the build before any dbt command, and the message shows the expected form.

The identity reads production and writes only the pull request datasets. The warehouse egress record names the CI identity: the `principalSet` of the pool and the variable `SCAFFOLD_WIF_PROVIDER`. It also names the two grants: BigQuery User on the CI project and BigQuery Data Viewer on each production dataset. The team checks the grants against this record.

A pull request from a fork or from Dependabot gets no warehouse credentials. For such a pull request, the workflow skips the build and prints `scaffold-dbt-warehouse: skipped, because a pull request from a fork or from Dependabot gets no warehouse credentials`. The free gates in `scaffold-ci.yml` still run.

### Targets of the billed tier

| Target | What it does |
|---|---|
| `scaffold-dbt-guard` | Free. Checks that each selected relation lands in the pull request's schemas. It needs no credentials. |
| `scaffold-dbt-warehouse` | Billed. Builds the changed models in the pull request's schemas. It needs warehouse credentials and `SCAFFOLD_PR`. |
| `scaffold-dbt-cleanup` | Drops the pull request's schemas. It needs `SCAFFOLD_PR`. |
| `scaffold-dbt-sweep` | Drops the schemas of closed pull requests. It needs `SCAFFOLD_OPEN`, the open pull request numbers. |

`make scaffold-dbt-guard` is a free gate, and `make scaffold-ci` runs it. It parses the base branch and the change, and it runs `dbt ls` with the CI target. It never connects to the warehouse. It uses the pull request number 0, because only the shape of the schema names matters. A relation outside the pull request's schemas fails with `<project>: <type> <node> writes to <database>.<schema>, outside the pull request's schemas`. The guard also fails on on-demand billing without a cost limit. Without a change to a model, it prints `nothing modified` and passes.

`make scaffold-dbt-warehouse` runs the billed build. The workflow sets `SCAFFOLD_PR` to the number of the pull request. To run it on your own machine, log in with your Google Application Default Credentials. Then set `SCAFFOLD_PR` to the number of an open pull request, and run the target. The build then bills your CI project. A local run creates the pull request datasets under your own account, and the nightly sweep cannot drop them. The build prints a note about this. Drop them with `make scaffold-dbt-cleanup` and the same `SCAFFOLD_PR`. If you run the build locally before CI builds the same pull request, CI cannot use your datasets and fails with a 403. Drop your datasets first.

### Cleanup and the sweep

When a pull request closes, the warehouse workflow drops its schemas. If dbt wrote the schema `<ci schema>_dbt_test__audit`, the cleanup drops it too. A pull request that GitHub cannot merge, or a cancelled run, can leave datasets, and the nightly sweep drops them. The sweep runs at 04:41 UTC, and you can also start it by hand. It lists the open pull requests and drops the schemas of every other pull request. If the list has 1000 or more open pull requests, the sweep drops nothing and fails, because the list can be incomplete. If the cleanup or the sweep cannot drop a dataset, it names the dataset, drops the others, and fails. A dataset that a person made in a local run is an example.

### Turn the billed tier on

At adopt, `/scaffold:adopt` asks once whether to turn the billed tier on, and then asks the six answers. Add-pack takes the same answers. In a repository that already has the dbt pack, `/scaffold:update-project` turns it on. The script is `scaffold.py update --dest . --answers <file>`, without `--add-pack`. These are the steps:

1. Write the six answers to a JSON file outside the repository.
2. Run `scaffold.py update --dest . --answers <file> --dry-run`.
3. Read the plan. It lists the two new workflows, `scripts/scaffold/dbt_warehouse.py` and the egress record. It can also list an `edit` line for the pre-commit `exclude`.
4. Run the same command without `--dry-run`.
5. Review the branch, and commit it.
6. Grant the CI identity its rights.
7. Set the repository variable `SCAFFOLD_WIF_PROVIDER`.
8. For a sqlfluff team only. If the answers change `dbt_adapter`, set `dialect` in your `.sqlfluff` to the new adapter. The update does not change that file, because your team owns it.

The run creates the branch `scaffold-update-<YYYYMMDD-HHMM>`. Copier renders the files of the billed tier: the two workflows, `scripts/scaffold/dbt_warehouse.py` and the new targets in `scaffold.mk`. Then the script writes the warehouse egress record `<decisions_dir>/NNNN-scaffold-warehouse-egress.md`, with the status "proposed". The run does not repeat the one-time steps of the pack: no rebaseline, no seed files, no bouncer baselines and no add-pack record. It refreshes the pre-commit `exclude` as add-pack does. The checks and the rollback are those of add-pack. Exit 0, 1 and 2 are those of add-pack. Exit 3 means only that the egress record was not written. It prints no list of steps left, and the message names how to leave the branch. A repository without the dbt pack is refused with `this repository has no dbt pack: add it with --add-pack dbt`. The change mode takes only the six answers of the billed tier, and `dbt_adapter` and `dbt_adapter_version`. Any other answer in the file is refused, because other dbt answers need the one-time steps of the pack.

The egress record names the CI identity and its two grants. It also names the pull request datasets, the cost limit and the data paths for the team to check. It also names the open decision: whether `scaffold-dbt-warehouse` becomes a required status check. One example of such a data path: a warehouse error message in the workflow log can show rows.

The billed tier adds three rules to the constitution:

- The billed build writes only into the pull request's own schemas. `make scaffold-dbt-guard` enforces it.
- Every billed CI run has a cost limit. On on-demand billing, `make scaffold-dbt-guard` enforces it. On editions, review enforces it.
- A built table is never empty unless it declares why. `make scaffold-dbt-warehouse` enforces it.

## FAQ

### Why does lint run sqlfmt in one repository and sqlfluff in another?

The lint gate follows the formatter that your team already uses. A repository has one style authority. Two formatters on the same lines can disagree, and then each one undoes the other. sqlfmt does not render Jinja, so package macros do not break it.

### Why does the gate use my dbt-bouncer version? What happens with a version that is too old?

The gate uses the team's pin so that the checks and the team's own runs agree. Custom checks in `dbt-bouncer.yml` can also depend on one version. The pack needs dbt-bouncer 4.0.0 or later, because 4.0.0 is the first release with `baseline` and `run --baseline`. Without a baseline, old debt fails every pull request. So adopt and add-pack refuse an older pin before any change. The message names the minimum version. Upgrade the team's pin, commit it, and run the command again.

### Why does the first run need network?

`uvx` downloads each pinned tool on its first use. If declared packages are not installed, `dbt parse` refuses to run. `dbt deps` contacts `hub.getdbt.com`, also with a lock. Later runs use the uv cache and `dbt_packages/`. The billed tier's guard and build parse the base branch in a git worktree. When the package files there are the same as in your branch, they reuse your `dbt_packages/` and run no `dbt deps`. A project without packages runs offline after the tools are cached. If `dbt deps` fails, the gate says so: `dbt deps failed (exit <code>); the first run needs network (hub.getdbt.com)`.

### Why are package macros not linted under sqlfluff?

The jinja templater cannot resolve a package macro such as `dbt_utils.generate_surrogate_key`. The dbt templater can, but it needs a warehouse connection, so it is not free. So the gate runs sqlfluff with `--ignore templating`. A file that fails only on a package macro is then not reported. The other rules still run on the rest of the file. A team `.sqlfluff` on the dbt templater needs no change: the gate ignores templating errors itself, and your `.sqlfluff` keeps its templater.

### Can I start a new dbt project?

Not yet. `scaffold.py new` with the dbt pack exits with `new dbt projects: not yet; adopt an existing dbt repo`. Create the dbt project first, commit it, and then run `/scaffold:adopt`.

### Does it work with Bitbucket Pipelines?

`make scaffold-ci` runs in any CI system that has `uv`, `git` and `make`. The scaffold renders GitHub Actions workflows only: `scaffold-ci.yml` and `scaffold-dbt-deps.yml`. With the billed tier, it renders four workflows: `scaffold-ci.yml`, `scaffold-dbt-deps.yml`, `scaffold-dbt-warehouse.yml` and `scaffold-dbt-sweep.yml`. For another CI system, call `make scaffold-ci` from your own pipeline. The weekly package upgrade and the `dbt_packages/` cache are then yours to set up. The billed build, the cleanup and the sweep are also yours to set up.

### What do the free gates not prove?

They do not prove that the data is correct. No free gate runs a model or reads a row. A dbt test, a column type and an empty table all need the warehouse. The free gates still need no warehouse. The billed tier is new in v0.4.0, and it is optional. It builds the changed models in the warehouse for each pull request. See [The billed tier](#the-billed-tier).

### A dbt-core upgrade fails to resolve. Why?

Some adapters accept only a narrow range of dbt-core versions. For example, dbt-databricks 1.12.0 refuses dbt-core 1.12.5, and dbt-databricks 1.12.6 accepts it. So a dbt-core upgrade can need an adapter upgrade in the same change. Adopt and add-pack check this before any write, and refuse a pair that does not install. The scaffold's own end-to-end tests run dbt-core 1.12.5 with adapters that include dbt-databricks 1.12.6 and dbt-postgres 1.11.0.

### I edited an answer in `.copier-answers.scaffold.yml` by hand, and the update fails. Why?

Copier checks the recorded dbt answers with its validators, which apply the answer rules of adopt. An answer that breaks a rule stops the update with `Validation error for question '<name>'`. Copier does not replace the answer with its default. Correct the value in the answers file, commit it, and run the update again.

### Why does the guard fail on my snapshot?

A legacy snapshot sets `target_schema`. dbt then writes the snapshot to that fixed schema, outside the pull request's schemas. The guard fails and names the node and its schema. Set `schema` on the snapshot instead. Then dbt's `generate_schema_name` puts it below the CI schema. The same rule applies to a model with a fixed schema. A snapshot outside the selection does not fail the guard.

### Why is my view not counted?

The presence check counts only tables, incremental models, snapshots and seeds. A view or an ephemeral model has no stored row count. A count query on a BigQuery view scans the view, and BigQuery bills that scan. So presence skips views and ephemeral models, and it prints how many it skipped. An empty view passes. A table that is empty on purpose sets `meta: {scaffold_allow_empty: "<reason>"}`.

### Why did the guard fail with "an engine change?" on v0.4.0?

In v0.4.0, the guard and the build required every node of `dbt ls` to have its database, alias and `config.materialized`. A unit test lacks some of these keys on both engines. dbt-core prints no database, alias or `config.materialized` for it, and dbt-oss prints no `config.materialized`. So a selection with a unit test failed with `dbt ls left out ... (an engine change?)`. Update to v0.4.1. It accepts a unit test with only `unique_id` and `resource_type`, and every other node keeps the strict check (decision 0009-8).

### Why does v2-oss rebuild my incremental models?

In a probe on DuckDB, `dbt clone` failed on engine v2-oss. On BigQuery, this is not tested yet. So on v2-oss, the build skips the clone step, and a changed incremental model builds in full in the pull request's schemas. The build says so: `engine v2-oss has no dbt clone: incremental models build in full`. That build scans the full model, and on on-demand billing the byte cap applies to it. On engine v1, the build clones the production table first. The release check of v0.4.0 showed a real table clone on BigQuery, with 0 bytes billed (decision 0009).

### What if adopt with v2-oss fails on a lock that dbt-core wrote?

dbt-oss rewrites a `package-lock.yml` that dbt-core wrote. Adopt then stops at the bouncer baseline with exit code 3. Do these steps on the adopt branch:

1. Run `dbt deps` with dbt-oss, at the version in `scripts/scaffold/dbt.yml`.
2. Commit `package-lock.yml`.
3. Run `make scaffold-dbt-bouncer-baseline`.
4. Commit each `.dbt-bouncer-baseline.json`.

### Can a pull request switch the dbt engine?

Yes, since v0.4.1. Change the answers `engine`, `dbt_version` and `dbt_adapter_version` with copier, as the header of `scripts/scaffold/dbt.yml` says. For example, to switch to v2-oss:

```bash
copier update -a .copier-answers.scaffold.yml --trust --defaults --vcs-ref v<version> -d engine=v2-oss -d dbt_version=2.0.5 -d dbt_adapter_version=
```

`v<version>` is the template release of your project, the `_commit` value in `.copier-answers.scaffold.yml`. `--vcs-ref` keeps that template version, so the pull request holds only the engine switch. This run has no preview and no rollback (decision 0008, A36). Copier refuses a tree with uncommitted changes, so commit your work first. The engine keys in `dbt.yml` then change with the answers. Then run `dbt deps` with the new engine, and commit the lock that it writes, in the same pull request. dbt-core and dbt-oss write the lock in different forms for the same package versions. The guard and the build parse the base branch with the engine of your branch. In that worktree, they accept the lock that the new engine writes, because the worktree is thrown away after the parse. The lock checks of your branch stay as they are.

### Can I use Databricks, Snowflake or Fabric?

Not yet for the billed tier. The free gates work on these adapters. The billed tier refuses them with `the billed tier supports bigquery in this release (duckdb for tests), not <adapter>`. A later release adds one adapter at a time, after a test account exists for it (decision 0008-4).

### Can I use the billed tier with dbt Mesh?

Not in v0.4.0 or v0.4.1. Adopt, add-pack and `update --answers` refuse the billed tier for a project with cross-project refs. The free gates still run. If a project gets cross-project refs after the billed tier is on, the guard skips with the note `scaffold-dbt-guard: <project>: skipped: the billed tier does not support dbt mesh (cross-project refs) in this release`. The guard prints one line for each project. Each other project gets the line `scaffold-dbt-guard: <project>: skipped, because another project in this repository uses dbt mesh`. So `make scaffold-ci` still passes. The build refuses with `<project>: the billed tier does not support dbt mesh (cross-project refs) in this release: the free gates still run`.

### `uvx` fails to install dbt on my machine. Why?

Without a pin, `uvx` takes the first Python that it finds. On some machines that is a very new Python, for example 3.14. Some dependencies of dbt have no wheels for it yet, so the install fails to resolve. Since v0.4.1, every dbt tool and every dbt script of the pack runs on Python 3.12 (`uvx --python 3.12` and `uv run --python 3.12`). On an older release, set `UV_PYTHON=3.12` in your shell, and run the command again.
