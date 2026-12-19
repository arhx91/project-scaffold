# dbt pack

The dbt pack adds four free gates to an existing dbt repository: lint, typecheck, test and audit. A gate is a make target that must pass. `make scaffold-ci` runs all of them. You add the pack with `/scaffold:adopt`, or later with `/scaffold:update-project`. A new dbt project is not supported yet.

## What the pack checks

Free means no warehouse, no credentials, no platform account and no cost. It does not mean offline: the first run needs network for the tool installs and for `dbt deps`. Under dbt platform orchestration, `scaffold-dbt-audit` also runs `dbt-jobs-as-code validate` on `jobs/*.yml`, offline.

Two optional parts exist. The billed tier (since v0.4.0) builds the changed models in the warehouse. See [The billed tier](#the-billed-tier). dbt platform orchestration (since v0.4.2) keeps dbt platform jobs as code. See [dbt platform orchestration](#dbt-platform-orchestration).

The pack uses these tools:

- dbt-core with your adapter package (`engine: v1`), or dbt-oss (`engine: v2-oss`), for `dbt parse` and `dbt deps`.
- dbt-bouncer for the team's conventions, with a baseline per dbt project.
- sqlfmt or sqlfluff for the SQL style, the one that your team already uses.
- dbt-loom on v1, to resolve the cross-project refs of a dbt Mesh project.
- dbt-jobs-as-code, only under dbt platform orchestration, for the jobs YAML.

Every tool runs through `uvx` with an exact version. The versions are in `scripts/scaffold/dbt.yml`, which copier renders from the answers. When your `uv.lock` locks dbt, the gates take the dbt versions from the lock instead. See [Which dbt the gates run](#which-dbt-the-gates-run). The pack adds nothing to your Python environment, your `pyproject.toml` or your requirements files.

Every gate works in this way:

- A gate runs once for each folder in `dbt_projects`. It runs an upstream project before its downstream project, in the order of each `dependencies.yml`.
- Each error starts with `scaffold-dbt-<gate>:`, and most errors name the project. A tool failure adds the last lines of the tool output.
- `dbt parse` reads a generated profile, `.scaffold/dbt/profiles.yml`. The gate writes it on every run, with one placeholder output for each `profile:` name in your projects. dbt parse never connects to the warehouse. Git ignores `.scaffold/dbt/`.
- Every dbt command runs with `DBT_SEND_ANONYMOUS_USAGE_STATS=false`, so dbt sends no usage statistics.
- The pack never edits `dbt_project.yml`, `packages.yml`, `dependencies.yml`, `profiles.yml`, or a team `.sqlfluff` or `dbt-bouncer.yml`.

## Targets

`scaffold.mk` adds each gate to the matching `SCAFFOLD_*_TARGETS` list, so `make scaffold-ci` runs them all.

| Target | What it does |
|---|---|
| `scaffold-dbt-lint` | sqlfmt or sqlfluff on the changed `.sql` files. A change without SQL gets a smoke run over all of them. |
| `scaffold-dbt-typecheck` | In each project: `dbt deps` for new or changed packages, then `dbt parse`. |
| `scaffold-dbt-test` | `dbt parse`, then dbt-bouncer against the project's baseline, then the baseline ratchet. |
| `scaffold-dbt-audit` | `package-lock.yml` matches the declared packages. Under dbt platform orchestration, `jobs/*.yml` is valid too. |
| `scaffold-dbt-bouncer-baseline` | Writes `.dbt-bouncer-baseline.json` in each project, once. Adopt runs it for you. |

Each gate first counts its input files and fails at zero. The lint gate prints `sql: N files`. The typecheck and audit gates print `dbt-projects: N files`, and the test gate prints `dbt-models: N files`.

## What each gate proves

### scaffold-dbt-typecheck

For each project with declared packages, the gate first checks the lock. `package-lock.yml` must exist, git must track it, and it must have no uncommitted changes. If `dbt_packages/` is missing or its key changed, the gate runs `dbt deps`. The key is a hash of the engine, the dbt version, the adapter version, the lock, `packages.yml` and `dependencies.yml`. The gate writes it to `dbt_packages/.scaffold-deps-key` after a good install. `dbt deps` silently rewrites a stale lock, so the gate checks the lock again after the install. Then it runs `dbt parse` with `--no-partial-parse --warn-error-options '{"error": ["NodeNotFoundOrDisabled"]}'`.

dbt does not fail on a test whose `ref()` names a missing model. It disables the test, sends one `NodeNotFoundOrDisabled` warning and exits 0. `dbt build` then skips the test without a word. The warning option turns that warning into an error. A later parse that starts from saved state in `target/` does not send the warning again, so the gate always parses in full. It passes `--no-partial-parse` and sets `DBT_PARTIAL_PARSE=false` for the parse, because on v2-oss an exported `DBT_PARTIAL_PARSE=true` wins over the flag. A full parse takes a little longer than a partial one. A test on a model that you disable on purpose sends no warning, so it does not fail the gate. The test gate runs the same parse.

A Mesh project on v1 resolves its upstream projects through dbt-loom. The gate reads `dbt_loom.config.yml` in the project folder. A relative manifest path in that file starts from the project folder. Without the file, the gate fails with `depends on project <name> but has no dbt_loom.config.yml (the mesh resolver)`.

- Proves: the YAML and the Jinja are valid, every `ref` and `source` resolves in models and in tests, and the upstream projects of a Mesh project resolve. It also proves that `dbt deps` does not change the lock.
- Does not prove: columns, data types, SQL that the warehouse accepts, or rows.

A `ref` that does not resolve gives `which was not found` on v1 and `DependencyNotFound` on v2-oss. In a test, it gives `depends on a node named '<name>' in package ''` on v1 and `NodeNotFoundOrDisabled` on v2-oss.

The gate turns the v2 parser of dbt-core 1.12 or later off for its own parse, because that parser lets a broken `ref` in a test pass. If your project sets `warn_error`, dbt-core refuses the gate's `--warn-error-options`. The gate then parses a second time without that option, and a broken `ref` still fails.

On success, the gate prints one line per project. The line names the tools and the file of their versions. An example: `scaffold-dbt-typecheck: .: dbt parse passed (dbt-core 1.12.7, dbt-duckdb 1.11.0 (versions from dbt.yml))`.

### scaffold-dbt-lint

The gate checks only the `.sql` files that changed against the base branch. A file that the change deletes is not checked. The gate prints `scaffold-dbt-lint: <project>: <formatter>: N changed of M files`. At zero files (M), it fails.

At zero changed files (N), the gate runs a smoke run over all M files and prints `no SQL changed; smoke run over M files`. A smoke run does not judge style. It checks that the formatter can read its configuration and parse each file. Without it, a broken configuration or a missing `macros/` folder stays green on every change without SQL. It fails only on the next SQL change, in a pull request that did not cause it.

- For a sqlfmt team, the gate runs `sqlfmt --check --diff`. A failure prints `failed formatting check.` and the diff. sqlfmt also formats the code inside Jinja tags, so it can change `'a'` to `"a"` inside `{{ }}`. If sqlfmt stops with a Python traceback, for example on a bad `[tool.sqlfmt]` section in `pyproject.toml`, or with an exit code other than 0, 1 or 2, the gate fails with `sqlfmt crashed (exit <code>); the output above names the cause`. Exit 2 gives `sqlfmt cannot parse a file (exit 2); the output above names it`, for example on a Jinja tag without its closing braces.
- The sqlfmt smoke run is `sqlfmt --check --quiet --no-progressbar --no-color` on all files. Format debt in these files passes. A crash or a file that sqlfmt cannot parse fails, with the lines above.
- For a sqlfluff team, the gate runs `sqlfluff lint --templater jinja --ignore templating`. A failure names the rule code, for example `LT01`. Files that the project's `.sqlfluffignore` lists are not counted and not checked. If sqlfluff stops with a Python traceback, or with an exit code other than 0 or 1, the gate fails with `sqlfluff crashed (exit <code>); the output above names the cause`. That is an error in the setup, not a finding in your SQL.
- The sqlfluff smoke run adds `--rules LT01 --exclude-rules LT01` to the same command. This switches one rule on and off again, so no rule runs and sqlfluff prints no warning. sqlfluff still loads the configuration and the macros and parses each file. A crash gives the `sqlfluff crashed` line. SQL that sqlfluff cannot parse (a `PRS` line) gives `sqlfluff cannot parse SQL in files this change did not touch (smoke run, exit 1); the output above names each file; fix it or list it in .sqlfluffignore`. Under `ignore = templating`, a templating error does not fail the smoke run. The typecheck gate renders the Jinja with `dbt parse`.

Two facts apply to a sqlfluff team:

- The gate always uses the jinja templater. A team setting `templater = dbt` does not apply to the gate, because the dbt templater needs a warehouse connection. The gate ignores templating errors itself. Your `.sqlfluff` keeps its templater.
- If no sqlfluff configuration applies to the project, the gate passes `--dialect` from the adapter. Adopt writes the seed `.sqlfluff` by the same rule. sqlfluff reads its configuration from these files: `.sqlfluff`, `pyproject.toml` with a `[tool.sqlfluff` section, and `setup.cfg`, `tox.ini` or `pep8.ini` with a `[sqlfluff` section. It looks in the project folder and in each parent folder up to the repository root. If one of these files exists there, the team's own dialect applies.

The adapter gives these dialects: bigquery, snowflake, databricks, postgres and duckdb keep their names, and fabric becomes `tsql`.

Adopt and add-pack write the seed `.sqlfluff` once. After that day, the file is your team's file. If you change `dbt_adapter` later with an update, the gate keeps the dialect of that file. Change the `dialect` line in `.sqlfluff` yourself, in the same commit.

- Proves: the style and the syntax of the SQL that you changed. This includes singular tests and `analyses/`, because they are `.sql` files too.
- Proves on a change without SQL: the formatter reads its configuration and parses every file.
- Does not prove: the style of unchanged files, what the SQL means, or package-macro calls under sqlfluff (see the FAQ).

For a sqlfluff team, `make scaffold-hooks` also installs the pre-commit hook `scaffold-dbt-lint`. It runs the same check on the staged `.sql` files, with the same pinned sqlfluff. A sqlfmt team keeps its own sqlfmt hook, and the pack adds none. If the pre-commit config of the team already has a hook whose id starts with `sqlfluff` (for example `sqlfluff-fix`), adopt adds no `scaffold-dbt-lint` hook, so each commit lints its SQL once. Adopt then stores the answer `dbt_lint_hook: false`, so an update keeps the choice, and the adoption record says why. The lint gate stays. Add-pack does the same. A project that adopted the pack before v0.6.0 switches the hook off with `scaffold.py update --dest . --answers <file>`, where the file holds `{"dbt_lint_hook": false}`.

Three settings in the seed `.sqlfluff` need a word:

- `ignore = templating`: the jinja templater cannot resolve package macros, so sqlfluff drops the templating errors. The layout and parse rules still run. The gate also passes `--ignore templating` itself, so a team file without this line gets the same check.
- ST06 (`structure.column_order`) stays on, because it is a sqlfluff default rule. It wants simple columns before calculations in a `select`. To turn it off, add `exclude_rules = ST06` under `[sqlfluff]` in your `.sqlfluff`.
- `load_macros_from_path = macros` is in the seed only if the project had a `macros/` folder on the day of adopt or add-pack. sqlfluff (probed with 4.3.0 and 4.5.0) crashes when this setting names a folder that does not exist. When your project creates `macros/` later, add these two lines to its `.sqlfluff`. Git keeps no empty folder, so commit at least one file in `macros/` with them:

```ini
[sqlfluff:templater:jinja]
load_macros_from_path = macros
```

An existing `.sqlfluff` is not rewritten. A project that adopted the pack before v0.7.1 can have the `load_macros_from_path` line without a `macros/` folder. Then sqlfluff crashes, and since v0.8.0 the smoke run shows the crash on every change, also on a change without SQL. To fix this, delete the `[sqlfluff:templater:jinja]` section with `load_macros_from_path` from `.sqlfluff`. Or create `macros/` and commit a file in it.

### scaffold-dbt-test

For each project, the gate runs `dbt parse`, because dbt-bouncer reads the manifest that parse writes. Then it runs `dbt-bouncer run --config-file dbt-bouncer.yml --baseline .dbt-bouncer-baseline.json` in the project folder. A failure that the baseline lists does not fail the gate. A new failure does: `dbt-bouncer found failures beyond .dbt-bouncer-baseline.json`.

Then the gate runs the ratchet on the baseline file. The ratchet compares the number of baselined failures with the base branch. If the number grows, the gate fails with `grew from <was> to <now> baselined bouncer failures`. The fix is the new failure, not a new baseline.

- Proves: the team's conventions in `dbt-bouncer.yml` hold for every new model and change, and the baseline does not grow. The minimal `dbt-bouncer.yml` that adopt writes checks that every model has a description (`check_model_description_populated`).
- Does not prove: that the dbt tests pass, that the data is correct, or that the team fixes the baselined debt.

### scaffold-dbt-audit

For each project with declared packages, the gate checks that `package-lock.yml` exists and is committed. Then it runs `dbt deps --lock`. If that command changes the lock, the lock is stale, and the gate fails. A project without packages prints `no packages declared; lock check skipped, so for packages this gate checked nothing`.

- Proves: the lock is consistent with `packages.yml` and `dependencies.yml`.
- Does not prove: that a lock body that someone edited by hand is correct, because the hash covers the package specifications only. It also does not prove that the packages are safe or maintained.

Under dbt platform orchestration, the gate also checks the jobs files of each project. It runs `dbt-jobs-as-code validate 'jobs/*.yml'` in the project folder. The command runs offline: it gets no `--online` and needs no token. The tool passes a file that declares no job, so the gate counts the inputs itself first:

| The project's `jobs/` folder | Result |
|---|---|
| Absent | A skip line: `scaffold-dbt-audit: <project>: no jobs/ folder; jobs validate skipped (no dbt platform jobs)` |
| Has no `*.yml` file | Fail: `<project>: jobs/ has no *.yml file: add the jobs YAML, or remove the folder if the project uses no dbt platform jobs` |
| Has a `*.yaml` file | Fail: `<project>: jobs/<name>.yaml: rename to .yml: dbt-jobs-as-code plan and sync read only *.yml` |
| Its `*.yml` files declare no job | Fail: `<project>: jobs/*.yml declares no job: dbt-jobs-as-code passes an empty file, so the gate fails it` |
| `validate` fails | Fail: `<project>: dbt-jobs-as-code validate failed (exit <code>):`, then the last lines of the tool output |

On success, the gate prints `scaffold-dbt-audit: <project>: <n> jobs file(s) valid (dbt-jobs-as-code validate, offline)`. One project with a broken `jobs/` folder does not stop the check of the other projects.

- Proves: each jobs file parses, its job identifiers are valid, and each job has the required fields and a valid cron.
- Does not prove: that the account, project and environment ids exist on the platform, or what `sync` changes. The plan comment on the pull request shows that. See [dbt platform orchestration](#dbt-platform-orchestration).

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
| `orchestration` | Who runs the dbt jobs. `self-hosted` (the default): your own CI or scheduler. `platform`: dbt platform jobs, kept as code in `jobs/*.yml` (Starter or Enterprise plan). See [dbt platform orchestration](#dbt-platform-orchestration). |
| `dbt_platform_plan` | Only with `platform`. Your dbt platform plan: `starter` (personal access tokens, one project) or `enterprise` (service tokens). The Developer plan has no API. No default. |
| `dbt_platform_host` | Only with `platform`. The host of your dbt platform access URL, for example `ab123.us1.dbt.com` (no `https://`). The account information page of dbt platform shows the URL. No default. |
| `dbt_jobs_sync` | Only with `platform`. `workflow`: a push to the base branch runs sync in the GitHub environment `scaffold-dbt-jobs` (needs a public repository, or GitHub Pro, Team or Enterprise). `manual` (the default): a person runs `make scaffold-dbt-jobs-sync` after each merge. |
| `engine` | `v1` (dbt-core with an adapter package) or `v2-oss` (dbt-oss). v2-oss has no postgres or fabric adapter, and it cannot resolve the cross-project refs of a Mesh project. |
| `dbt_adapter` | bigquery, snowflake, databricks, postgres, fabric or duckdb. |
| `dbt_version` | The exact dbt version: 1.x on v1, 2.x on v2-oss. |
| `dbt_adapter_version` | The exact adapter version. Empty on v2-oss. |
| `dbt_bouncer_version` | The exact dbt-bouncer version. It must be 4.0.0 or later. |
| `sql_formatter` | `sqlfmt` or `sqlfluff`. |
| `sql_formatter_version` | The exact version of that formatter. |

The billed tier adds eight questions. A BigQuery team answers up to six of them, and a Fabric team answers five. See [The answers of the billed tier](#the-answers-of-the-billed-tier). The rules of the three platform answers are in [The answers](#the-answers).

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
- The platform answers break a rule of [The answers](#the-answers), for dbt platform orchestration.

The last check needs network. Before any write, adopt runs `uvx` with `--version` for each pinned tool: dbt with the adapter (or dbt-oss), dbt-bouncer and the SQL formatter. Under dbt platform orchestration, it also runs dbt-jobs-as-code. A version that does not exist fails. A pair that cannot install together also fails, for example dbt-core 1.12.7 with dbt-databricks 1.12.0. The `--dry-run` runs the same check.

## Add the pack to an adopted repository

A repository that you adopted without the dbt pack can get it later. If `detect` finds dbt projects and the answers have no `dbt`, `/scaffold:update-project` offers the pack. It asks the same questions as adopt. The script is `scaffold.py update --dest . --add-pack dbt --answers <file>`, and `--dry-run` prints the plan.

The run creates the branch `scaffold-update-<YYYYMMDD-HHMM>`. If that name exists from an earlier run in the same minute, the run adds `-2`, `-3` and so on. Copier updates the template with `dbt` added to `packs`. Then the script moves the `.sql` suppressions in `.scaffold/guard.baseline` to the pack's rules, and does steps 3 and 4 of adopt. Last, it writes the record `<decisions_dir>/NNNN-scaffold-add-pack-dbt.md`.

The record has the status "proposed". It names a source for each tool version: a team pin such as `uv.lock`, the scaffold pin, or the answer. Check each version against its source. Then set the status to "accepted" in the commit that adds the pack.

A dbt project with no `.sql` file fails the lint and test gates, because both refuse zero input files. The test gate also runs dbt-bouncer, and its seed check fails a model without a description. Add one model with a description before you run `make scaffold-ci`.

add-pack refuses what adopt refuses for dbt, including the pin check. It also refuses a dirty tree and a repository that is not adopted. It refuses a repository that already has the pack, and a project on a newer template than the plugin.

Add the pack in a change that does nothing else. The guard ratchet accepts the move of the `.sql` suppressions in the change that adds the pack. So in that one change, new `-- noqa` debt in `.sql` files can also pass.

If adopt wrote the scaffold's pre-commit `exclude`, add-pack adds the pack's owned paths to it, for example `.github/workflows/scaffold-dbt-deps.yml`. Your own alternatives in that line stay. The record names the outcome.

Add-pack reads the pre-commit config and the workflows of the team, as adopt does. If a team hook already runs sqlfluff, add-pack adds no `scaffold-dbt-lint` commit hook. The record lists the workflows of the team that run `dbt build`, `dbt run` or `dbt test`. `scaffold-ci` runs none of these commands, so those workflows stay the team's build and test of the data.

If the repository has no scaffold `exclude`, add-pack makes no edit. The file has no top-level `exclude`, or the team changed the line so that add-pack does not find the adopt-day pattern. Then the record says `not refreshed` and lists the owned paths that your `exclude` does not cover. Add these paths to your own `exclude` by hand.

Since v0.6.0, a plain update (`/scaffold:update-project`) also refreshes the line when a new version adds an owned path.

If you added the pack with v0.3.0, your `exclude` does not hold `.github/workflows/scaffold-dbt-deps.yml`. A plain update does not add it, because the render of your own version already has that path (decision 0007-3). Since v0.6.0, the `pre-commit exclude:` line of the update output says that your line does not cover this path. Add this path to the `exclude` by hand.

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

The scaffold pins are dbt-core 1.12.7, dbt-oss 2.0.11, dbt-bouncer 4.8.0, sqlfluff 4.5.0, sqlfmt 0.32.0, dbt-loom 0.9.6 and dbt-jobs-as-code 1.23.0. Three more pins have no team source: DuckDB 1.5.6 on the duckdb adapter, and mssql-python 1.18.0 and azure-identity 1.27.0, the Fabric client of the warehouse script. `template/pins.yml` holds every scaffold pin.

## Which dbt the gates run

Since v0.8.0, the gates read two sources for the dbt versions. This is the rule:

- The engine is v1, and `uv.lock` at the root holds `dbt-core` and the adapter of `dbt.yml`. Then the gates take the versions from `uv.lock`. They take `dbt-core`, the adapter, `dbt-common`, `dbt-adapters`, `duckdb` and `dbt-loom`, each one that the lock holds. `duckdb` counts only on the duckdb adapter.
- Else the gates take the versions from `scripts/scaffold/dbt.yml`. Engine v2-oss always uses `dbt.yml`.
- The gates do not read `poetry.lock` or `requirements*.txt`.

Why: Dependabot bumps dbt in `uv.lock`, and `dbt.yml` changes only with a scaffold update. The billed tier builds in the warehouse with the same dbt. So on BigQuery and Fabric, a Dependabot dbt bump also changes the dbt of the warehouse build. Before v0.8.0, the gates passed on a dbt that the project did not run, for example in each Dependabot pull request. Now a Dependabot pull request runs the gates on the new dbt. The other packages of the dbt environment, for example `agate` or `protobuf`, do not come from the lock. `uvx` takes their newest release that fits.

The green line of the typecheck gate names the source: `dbt parse passed (dbt-core 1.11.17, dbt-duckdb 1.10.1 (versions from uv.lock))`.

These are the errors of the lock rule:

| Error | Cause | Fix |
|---|---|---|
| `the dbt versions in uv.lock do not install with the gate's tools: <uv output>` | `uvx` cannot install the versions of the lock next to a tool of the gate. For example, dbt-loom 0.9.6 needs a dbt-core below 1.13. The error comes from `dbt deps` or from `dbt parse`, and also from the audit and the weekly package upgrade. | Change the versions in `uv.lock`, or wait for a scaffold release with a newer dbt-loom. |
| `uv.lock holds several versions of <package> and none (or more than one) is for Python 3.12: the gates cannot pick one` | The lock holds one version for each range of Python, and no single entry is for Python 3.12. The gates run dbt on Python 3.12. | Lock the package with one version for Python 3.12. |
| `uv.lock: not valid TOML: <reason>` | The lock is broken. | Run `uv lock` again. |

On engine v1, the last two errors fail every dbt gate, the lint and the audit too, because each gate reads the versions first.

The key of `dbt_packages/` holds the dbt and the adapter versions that the gate runs. The CI cache key of `dbt_packages/` holds the same versions from `dbt.yml`, and a hash of `uv.lock`. So after a version bump, the gates install the packages again, once.

On the billed tier with the duckdb adapter, the warehouse script uses the same DuckDB as the dbt environment. Its make line asks the gates with `dbt_gates.py duckdb-version`. Before it starts, the script checks its own DuckDB. If the two differ, it stops with `the warehouse script runs DuckDB <x>, but the dbt gates run DuckDB <y> (versions from <source>)`.

Adopt and add-pack check that the pins install together before any change. That check uses the versions of the answers, not the lock. So a lock whose dbt-core is outside the range of dbt-loom passes the check. The first dbt run then fails with the `uv.lock` error above. That run is the bouncer baseline step of adopt or add-pack (exit 3, after the changes), or the first gate.

To change the dbt version in `dbt.yml`, run `scaffold.py update --dest . --answers <file>`, where the file holds `{"dbt_version": "<X.Y.Z>"}`. The update checks that the new version installs. With `uv.lock` as the source, `dbt.yml` is only the fallback.

## The adoption record

The adoption record, or the add-pack record, names the dbt setup:

- the dbt projects, the engine and the adapter
- each tool version with its source, for example `team uv.lock`, `scaffold pin` or `answer`
- the number of baselined failures in each bouncer baseline
- with the billed tier, one line such as `Billed tier: on (BigQuery, on-demand, maximum_bytes_billed 10000000000)` or ``Billed tier: on (Fabric, CI warehouse `acme_ci_wh`, workload identity)``
- with dbt platform orchestration, one `Orchestration: dbt platform` line. It names the plan, the host and the sync path. It also says that the free gates parse with the answered engine, and that the platform's environments choose their own dbt version

Only the adoption record lists the open decisions of the billed tier:

- with the billed tier, whether `scaffold-dbt-warehouse` becomes a required status check
- with the billed tier on Fabric, whether the team accepts the Fabric CI risk. The billed build waits for it

The source `answer` means that the value came from you, not from a detected source.

## Packages and the weekly upgrade

Dependabot and Renovate have no dbt ecosystem. So the pack adds the workflow `.github/workflows/scaffold-dbt-deps.yml`. Once a week, it runs `dbt deps --upgrade` in each project that declares packages, with your exact dbt version. The workflow has two outputs:

- If a `package-lock.yml` changed, a pull request from the branch `scaffold/dbt-deps`. dbt changes the lock only inside the versions that `packages.yml` allows. Each run rewrites that branch, so do not push your own commits to it.
- One issue with the title "scaffold-dbt-deps: newer dbt package releases need a packages.yml change". It lists each package whose newer release your `packages.yml` blocks: an exact pin, or a range with a cap below the latest release. `dbt deps --upgrade` cannot take these releases. Change the version in `packages.yml` by hand, then run `dbt deps` and commit the lock. The workflow rewrites the list every week. If the list is empty, the workflow closes the issue.

The workflow needs two repository options in GitHub: "Allow GitHub Actions to create and approve pull requests", and Issues turned on. If Issues are off, the issue step fails after the pull request step, so the lock pull request still opens. The workflow opens the pull request with `GITHUB_TOKEN`. GitHub then starts the CI checks of that pull request only after a maintainer approves the run.

In CI, `scaffold-ci.yml` caches each project's `dbt_packages/`. The cache key holds the dbt version and a hash of `package-lock.yml`, `packages.yml` and `dependencies.yml`.

## The billed tier

The billed tier is optional, and it is off by default. When you turn it on, each pull request builds its changed models in the warehouse, in the pull request's own schemas. In this release, the billed tier supports BigQuery and Microsoft Fabric Data Warehouse. DuckDB serves the scaffold's own tests. BigQuery bills these builds to your CI project. Fabric runs them on the capacity of the workspace, and production uses the same capacity. The decisions behind the billed tier are in [decision 0008](../decisions/0008-v0.4.0-billed-tier.md). The Fabric decisions are in [decision 0012](../decisions/0012-v0.5.0-fabric-billed-tier.md).

The billed tier adds these parts:

- The workflow `.github/workflows/scaffold-dbt-warehouse.yml`. It builds each pull request. When the pull request closes, it drops the pull request's schemas.
- The workflow `.github/workflows/scaffold-dbt-sweep.yml`. Each night, it drops the schemas of closed pull requests.
- The free gate `scaffold-dbt-guard`. It is part of `make scaffold-ci`.
- The script `scripts/scaffold/dbt_warehouse.py`, and three rules in the constitution.
- The warehouse egress record `<decisions_dir>/NNNN-scaffold-warehouse-egress.md`.
- On Fabric only, the Fabric CI risk record `<decisions_dir>/NNNN-scaffold-fabric-ci-risk.md`. The build waits until the team accepts it. See [The Fabric CI risk record](#the-fabric-ci-risk-record).

### The pull request's schemas

The CI schema of a project is `<production schema>_pr_<number>`, in the CI database (`dbt_ci_database`). On BigQuery, the CI database is a GCP project, and each schema is a dataset. On Fabric, the CI database is the CI warehouse. For example, the production schema `analytics` and pull request 7 give `analytics_pr_7`. Under dbt's default `generate_schema_name`, a custom schema `finance` becomes `analytics_pr_7_finance`. Each schema that is `analytics_pr_7` or starts with `analytics_pr_7_` belongs to pull request 7. The schema `analytics_pr_70` belongs to pull request 70. Cleanup and the sweep match the names exactly, so they never drop the schemas of another pull request.

### What the billed tier proves

On Fabric, the build first runs the self-check, once for the whole run. It checks the risk record and the DENY on production. See [The CI identity on Fabric](#the-ci-identity-on-fabric). Then the build runs these steps for each dbt project, in the order of each `dependencies.yml`:

1. The cost limit. On BigQuery on-demand billing, the CI profile must set `maximum_bytes_billed`. On Fabric, the CI profile must set `query_timeout`. Without it, the project fails before any dbt command.
2. The production state. The build checks out the merge base with the base branch in a git worktree. It parses each project there against the production target. No artifact storage is necessary.
3. The selection. `dbt ls --select state:modified+` selects the changed nodes and their children. A project that does not exist on the base branch selects every node.
4. The relation guard. Each selected relation must land in the pull request's schemas.
5. The production check. Each parent outside the selection must exist in production. A missing parent fails with `production relation <name> does not exist: deploy the base branch first (the build defers to production)`.
6. The clone, on engine v1 only. `dbt clone` copies the selected incremental models that production already has. Fabric cannot clone across warehouses, so on Fabric the build skips the clone. It prints `Fabric cannot clone across warehouses: incremental models build in full`.
7. The build. `dbt build --select state:modified+ --defer --favor-state` builds and tests the selection. A project that is new on the branch builds every node without `--defer`. The workflow log shows dbt's output of the clone and the build.
8. The presence check. Each table, incremental model, snapshot and seed in the selection must have rows. On BigQuery, the check reads the row count from the table metadata, so it runs no query. Fabric gives no row count in its catalog, so the check counts the rows of each of these tables with `count_big(*)`.

- Proves: each changed model and each model downstream of it builds against the production state. Its dbt tests pass. Each relation lands only in the pull request's schemas, and a built table is not empty.
- Does not prove: the run time or the cost of the production run at full data volume. It also does not prove the result on another adapter, or the models that the change does not select.

A pull request that changes no model and no test passes. The build then prints `scaffold-dbt-build: <project>: nothing modified`, and it sends no query. A pull request that changes only tests or unit tests runs them against production, with `--defer --favor-state`. The build then prints `scaffold-dbt-build: <project>: no model changed: running <n> changed test(s) against production`, and it builds no model. A failed step in the build of one project stops that project, and the other projects still build. Some failures come before the projects, and they stop the whole run. These are the parse of the production state, the mesh refusal, the connection to the warehouse and, on Fabric, the self-check.

### The answers of the billed tier

| Question | What it decides |
|---|---|
| `dbt_billed_tier` | `true` turns the billed tier on. The default is `false`. |
| `dbt_ci_database` | BigQuery: the GCP project that holds the pull request datasets. Fabric: the CI warehouse that holds the pull request schemas. It must be in the workspace of production, and it must not be a production warehouse. |
| `dbt_prod_targets` | The production database and schema of each dbt project, as `{project: {database: ..., schema: ...}}`. The build defers to them. On Fabric, `database` is the production warehouse. |
| `bigquery_location` | BigQuery only. The location of the production datasets, for example `EU` or `us-east1`. The pull request datasets use it too. |
| `bigquery_billing` | BigQuery only. `on-demand` or `editions`. On on-demand, the CI profile caps the bytes of each query. On editions, your reservation caps the cost, and the cost rule is enforced by review. |
| `bigquery_maximum_bytes_billed` | BigQuery on-demand only: the most bytes that one CI query can bill. The default is 10 GB. A larger query fails. |
| `fabric_sql_host` | Fabric only. The SQL endpoint of the workspace, for example `abc-def.datawarehouse.fabric.microsoft.com`, without `https://`. It is the SQL connection string of a warehouse in the workspace. All warehouses of one workspace have the same endpoint. The CI profile always sets it as `host`. |
| `fabric_query_timeout` | Fabric only. The most seconds that one dbt statement of the CI profile can run. The default is 1200, and the maximum is 1200. A longer statement stops, and the server cancels it. dbt can try a query three times, and three times 1200 seconds fits the 60 minutes of the build job. The own reads of the warehouse script have no such limit. The time limit of the job stops them. |

On Fabric, the billed tier needs engine `v1` and a `dbt_adapter_version` of 1.12.0 or later. Older dbt-fabric versions connect through ODBC, which the runner does not have. The billed tier on Fabric builds in a warehouse, not in a lakehouse.

Here is a file with the six BigQuery answers, for one dbt project at the repository root:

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

Here is a file with the five Fabric answers, for the same project:

```json
{
  "dbt_billed_tier": true,
  "dbt_ci_database": "acme_ci_wh",
  "dbt_prod_targets": {".": {"database": "acme_prod_wh", "schema": "analytics"}},
  "fabric_sql_host": "abc-def.datawarehouse.fabric.microsoft.com",
  "fabric_query_timeout": 1200
}
```

### The CI identity on BigQuery

The workflow logs in to Google Cloud without a stored key. GitHub gives the job a short-lived token, and Google's workload identity federation exchanges it for access to BigQuery. The scaffold cannot grant or check these rights from the repository. Your team grants them in Google Cloud. These steps follow the README of `google-github-actions/auth`. The release check of v0.4.0 ran them on a sandbox project, and v0.4.1 fixed what it found (decision 0009).

1. Create a separate GCP project for CI. This is recommended, because the CI cost and the pull request datasets then stay apart from production. Put its name in `dbt_ci_database`. The nightly sweep of a repository works on the whole CI project. So give each repository its own CI project, or its own production schema names.
2. Enable the Security Token Service API (`sts.googleapis.com`) in the project that holds the pool. Keyless login needs it.
3. Create a workload identity pool and a provider for GitHub Actions. Map the GitHub claim `repository` to the attribute `attribute.repository`.
4. Give the provider an attribute condition that admits only your repository, for example `assertion.repository == '<owner>/<repo>'`. Without this condition, any GitHub repository can use the pool.
5. Grant the role BigQuery User on the CI project to the `principalSet` of your repository in that pool.
6. Grant the role BigQuery Data Viewer on each production dataset to the same `principalSet`. Add it to the dataset's access list as a READER entry with `iamMember: <principalSet>`. For example, save the list with `bq show --format=prettyjson`, edit its `access` list, and apply it with `bq update --source <file> <project>:<dataset>`. `bq add-iam-policy-binding` on a dataset can fail with `This feature requires allowlisting`.
7. Set the repository variable `SCAFFOLD_WIF_PROVIDER` to the full name of the provider. The form is `projects/<number>/locations/global/workloadIdentityPools/<pool>/providers/<provider>`.

The build makes the `principalSet` an OWNER of each pull request dataset. The nightly sweep runs as another member of the same set, so it can drop the dataset. No grant is necessary for this. The workflow passes `SCAFFOLD_WIF_PROVIDER` to the build, and the build makes the `principalSet` from it and from the repository name. A value in another form stops the build before any dbt command, and the message shows the expected form.

The identity reads production and writes only the pull request datasets. The warehouse egress record names the identity (the `principalSet` of the pool and the variable `SCAFFOLD_WIF_PROVIDER`) and its two grants: BigQuery User on the CI project, and BigQuery Data Viewer on each production dataset. The team checks the grants against this record.

A pull request from a fork or from Dependabot gets no warehouse credentials. For such a pull request, the workflow skips the build and prints `scaffold-dbt-warehouse: skipped, because a pull request from a fork or from Dependabot gets no warehouse credentials`. The free gates in `scaffold-ci.yml` still run. The same applies on Fabric.

### The CI identity on Fabric

The workflow logs in to Fabric without a stored secret. GitHub gives each job a short-lived token. A federated credential on an Entra app exchanges it for an Entra token. dbt-fabric and the warehouse script request that token themselves, so the workflow has no login step. The scaffold cannot grant these rights from the repository. A workspace Admin grants them in Entra and in Fabric. Each build checks one of them, the DENY, before it builds.

Use two service principals: one Entra app for CI (the CI app), and another one for the production deploys. The DENY below blocks every identity that uses the CI app, so the production deploys must not use it.

1. Create a CI warehouse in the workspace of production. Put its name in `dbt_ci_database`. Fabric cannot query across workspaces, so the build reads production only from the same workspace. The nightly sweep of a repository works on the whole CI warehouse. So give each repository its own CI warehouse, or its own production schema names.
2. Register the CI app in Entra. Note its client ID and the tenant ID.
3. Give the CI app the Contributor role on the workspace. With this role, it builds in the CI warehouse and reads production.
4. Read how GitHub forms the subject of the repository: `gh api repos/<owner>/<repo>/actions/oidc/customization/sub`. If the answer holds `sub_claim_prefix`, use that prefix. Some repositories have an immutable subject, with the numeric IDs of the owner and the repository, for example `repo:acme@1234/dbt-models@5678`. GitHub uses it for a repository created after 2026-07-15, for a repository renamed or transferred after that date, and for a repository that opted in. A subject made from the names fails for such a repository with `AADSTS700213`.
   - The GitHub REST docs list `sub_claim_prefix` and `use_immutable_subject`, but they do not mark them as required. Without `sub_claim_prefix`, check three things. First, `use_default` is `true`. Second, `use_immutable_subject` is not `true`, so the repository did not opt in. Third, the repository was created on or before 2026-07-15, and it was not renamed or transferred after that date. Use the name form of the default subject only when all three are true. That prefix is `repo:<owner>/<repo>`, so the pull request subject is `repo:<owner>/<repo>:pull_request`.
   - If `use_default` is `true` and the second or the third check fails, use the ID form: `repo:<owner>@<owner ID>/<repo>@<repository ID>`. `gh api repos/<owner>/<repo> --jq '.owner.id, .id'` prints the two IDs.
   - The third check is there because the GitHub docs do not say whether `use_immutable_subject` reads `true` after a rename or a transfer. The scaffold did not test a repository without `sub_claim_prefix`.
   - If `use_default` is `false`, the repository or its organization uses a custom subject template. Then the subject follows `include_claim_keys`, and the steps below do not apply as written.
5. Add two federated credentials to the CI app. Each one has the issuer `https://token.actions.githubusercontent.com` and the audience `api://AzureADTokenExchange`.
   - For pull requests, the subject `<prefix>:pull_request`. The build and the cleanup use it.
   - For the sweep, the subject `<prefix>:ref:refs/heads/<default branch>`. GitHub runs the scheduled sweep on the default branch.
6. Wait a few minutes after a change to a credential, before the first run. In testing, logins failed for about two minutes after a change.
7. Apply the DENY on every warehouse in the workspace, except the CI warehouse. Also apply the lakehouse DENY on the SQL endpoint of each lakehouse in the workspace. See below.
8. Set the repository variables `SCAFFOLD_FABRIC_TENANT_ID` (the tenant ID) and `SCAFFOLD_FABRIC_CLIENT_ID` (the client ID of the CI app). They are variables, not secrets, because an ID gives no access.

A workspace Admin applies the DENY. The Contributor role gives the CI app CONTROL on every warehouse in the workspace, not only on production. So connect to each warehouse of the workspace, except the CI warehouse, and run this statement once. Replace `<warehouse>` with the name of the warehouse, and `<CI app>` with the display name of the CI app.

```sql
DENY ALTER, CREATE SCHEMA, CREATE TABLE, CREATE VIEW, DELETE, INSERT, UPDATE ON DATABASE::<warehouse> TO [<CI app>];
```

The DENY covers the whole warehouse, also the schemas that someone makes later. SELECT stays, so the build can defer to production. Three rules apply:

- The DENY must name the CI app directly. The self-check reads only the rows that name the app. It cannot see a DENY through an Entra group or a database role, so it stops the build.
- Keep the display name of the CI app. Fabric finds the app by that name. A rename after the DENY can make the self-check find no rows, and it then stops the build.
- Apply the DENY on every warehouse in the workspace, except the CI warehouse. The self-check reads only the warehouses in `dbt_prod_targets`. It does not check the other warehouses, for example a warehouse that holds source data. Such a warehouse has no DENY unless the team adds one.

A lakehouse in the workspace has a SQL endpoint too. A lakehouse SQL endpoint refuses table writes through T-SQL, but it allows views, functions and stored procedures. So connect to the SQL endpoint of each lakehouse in the workspace, and run the lakehouse DENY once: `DENY ALTER, CREATE SCHEMA, CREATE VIEW ON DATABASE::<lakehouse> TO [<CI app>]`. The set covers what dbt writes there: a schema and a view. The scaffold did not test a DENY on a lakehouse SQL endpoint. It is an inference that Fabric accepts it there and that the Contributor role reaches the endpoint. The self-check does not read a lakehouse SQL endpoint. Replace `<lakehouse>` with the name of the lakehouse. Microsoft Learn lists what the endpoint allows: [What is the SQL analytics endpoint for a lakehouse?](https://learn.microsoft.com/en-us/fabric/data-engineering/lakehouse-sql-analytics-endpoint).

The self-check runs before any dbt command, in this order:

1. The risk record. The newest Fabric CI risk record on the base branch must have the status `accepted`. See [The Fabric CI risk record](#the-fabric-ci-risk-record).
2. The identity, on each production warehouse. The check must reach that warehouse, as its own database user, not as `dbo`. Its login must be the CI app of `SCAFFOLD_FABRIC_CLIENT_ID`.
3. The DENY, on each production warehouse. Each permission of the DENY above needs a DENY row at the database level.

A read that fails or returns nothing stops the build. It never counts as a pass. A missing permission stops the build with `the CI identity can still <permissions> in the production warehouse <name>: apply the DENY in docs/packs/dbt.md (section 'The CI identity on Fabric') before this tier builds`.

The DENY stops mistakes in honest code that the guard cannot see, for example a hook, a macro or a `run_query` that writes to production. The guard already stops a model with a fixed production schema, before any build. The DENY does not make production safe from pull request code. The CI app keeps CONTROL on the production warehouse and the Contributor role on the workspace. The risk record names what this means for your team. To close the gap, see [Hardening on GitHub Enterprise](#hardening-on-github-enterprise).

The Fabric build runs only in CI. A local build stops at the self-check, because a developer login has no DENY. The message then ends with `The Fabric build runs only in CI: a developer login has no DENY.` Cleanup and the sweep can run on your machine. Log in with `az login` first. Without a GitHub token, the script and dbt-fabric use your `az` session.

The egress record names the CI app, its Contributor role on the workspace, and the DENY on the warehouses of the workspace. It also names the shared capacity as a review item, because CI load can slow production. The team checks the grants against this record.

### Hardening on GitHub Enterprise

The scaffold did not test this setup, and this release does not render it. This section is an inference from the GitHub docs. A GitHub environment with required reviewers holds each billed job until a person approves it. With the steps below, pull request code reaches the warehouse only after that approval. Required reviewers need a public repository or GitHub Enterprise. On GitHub Free, Pro and Team, the GitHub docs offer them for public repositories only.

1. Create an environment in the repository, for example `scaffold-dbt-warehouse`, and add the required reviewers.
2. Add `environment: scaffold-dbt-warehouse` to the jobs `build` and `cleanup` in `.github/workflows/scaffold-dbt-warehouse.yml`. This file is owned. A later template update merges its changes with yours, and it can stop on a conflict there.
3. A job in the environment gets the subject `<prefix>:environment:scaffold-dbt-warehouse`. Add a federated credential with that subject to the CI app.
4. Delete the federated credential with the subject `<prefix>:pull_request`. A pull request can change the workflow file and remove the `environment:` line. Without that credential, such a job cannot log in.

Keep the credential of the sweep. The sweep runs only the code of the default branch.

The gate is only as good as the review. Approve a run only after you read the diff of the pull request, also the changes to workflow files.

The cost: each billed build waits for a reviewer. Each cleanup also waits. The nightly sweep drops the schemas that a cleanup without approval leaves.

### The Fabric CI risk record

When the billed tier turns on for Fabric, the scaffold writes the record `<decisions_dir>/NNNN-scaffold-fabric-ci-risk.md`, with the status `proposed`. It writes the record after the egress record, at adopt, at add-pack and in a run of `update --answers` that turns the tier on. At adopt, the adoption record also lists the decision as open. Add-pack and `update --answers` write the egress record and the risk record. They do not change the adoption record.

The record says these things:

- The CI app has the Contributor role on the workspace, and so CONTROL on each warehouse in it, production too. The DENY stops mistakes.
- What the DENY does not stop. The record tells the team to assume that unreviewed pull request code can get past the DENY and then write to or drop production. It gives the test results behind this, and it says that the ways around the database-wide DENY were not tested.
- The DENY binds T-SQL only. A workspace Contributor can likely change or delete Fabric items, such as a warehouse, through the Fabric portal or the REST API.
- Two ways to close the gap, each with its cost: the reviewer gate of [Hardening on GitHub Enterprise](#hardening-on-github-enterprise), and a CI identity with no production role. The second way needs a CI workspace with its own copy of the source data, because Fabric cannot query across workspaces. The billed tier in this release does not support that setup.

The scaffold cannot judge this risk for your team. So `scaffold-dbt-warehouse` refuses to build until the team accepts the record. The free gates still run.

To accept the record:

1. Read the record with the people who own production.
2. Change its status line to `**Status:** accepted`.
3. Merge the change into the base branch through a reviewed pull request.

The build reads the record on the base branch, at the merge base of the pull request. So the pull request that accepts the record still fails its own build. A pull request branch that started before the merge also reads the old status. Update it from the base branch. If the folder holds several risk records, the record with the highest number counts.

Make `scaffold-dbt-warehouse` a required status check only after the team accepts the risk record. While a risk record is `proposed`, the check fails on every pull request, also on the pull request that accepts it. If the check is already required, an admin merges that pull request, or the team lifts the rule for it. The same applies at each later turn-on of the tier, for example after a switch of the adapter.

The pull request that turns the tier on holds the new risk record, and the base branch does not hold it yet. At the first turn-on, the base branch holds no risk record, so the build of that pull request stops too. At a later turn-on, the base branch still holds the older risk record. The build of that pull request then follows the status of that older record. Merge that pull request first. Then accept the record in a second, reviewed pull request. A turn of the tier off and on again does not help. It writes a second egress record and a second risk record, and the build stays red.

| On the base branch | Message |
|---|---|
| The status is `proposed` | `accept or reject <path> first: the Fabric billed tier waits for the team's decision on its CI risk` |
| The status is `rejected` | `the team rejected the Fabric CI risk (<path>): turn the billed tier off or close the gap first` |
| No risk record, but the pull request holds one | `the risk record <path> is not on the base branch yet: merge this pull request, then accept the record in a reviewed pull request` |
| No risk record, and the pull request holds none | `found no Fabric CI risk record (NNNN-scaffold-fabric-ci-risk.md) in <folder> on the base branch: turn the billed tier off and on again to write it, and merge it after review` |
| Another status | `the risk record <path> has the status <word>: the team must set it to accepted or rejected` |

With `rejected`, the build stays blocked. Turn the billed tier off, or close the gap and then set the status to `accepted`.

### Targets of the billed tier

| Target | What it does |
|---|---|
| `scaffold-dbt-guard` | Free. Checks that each selected relation lands in the pull request's schemas. It needs no credentials. |
| `scaffold-dbt-warehouse` | Billed. Builds the changed models in the pull request's schemas. It needs warehouse credentials and `SCAFFOLD_PR`. On Fabric, it runs only in CI. |
| `scaffold-dbt-cleanup` | Drops the pull request's schemas. It needs `SCAFFOLD_PR`. |
| `scaffold-dbt-sweep` | Drops the schemas of closed pull requests. It needs `SCAFFOLD_OPEN`, the open pull request numbers. |

`make scaffold-dbt-guard` is a free gate, and `make scaffold-ci` runs it. It parses the base branch and the change, and it runs `dbt ls` with the CI target. It never connects to the warehouse. It uses the pull request number 0, because only the shape of the schema names matters. A relation outside the pull request's schemas fails with `<project>: <type> <node> writes to <database>.<schema>, outside the pull request's schemas`. The guard also fails without a cost limit, on BigQuery on-demand billing and on Fabric. Without a change to a model, it prints `nothing modified` and passes.

`make scaffold-dbt-warehouse` runs the billed build. The workflow sets `SCAFFOLD_PR` to the number of the pull request.

The make targets add the warehouse client to the script with `uv run --with`. To run the script directly with `uv run --script`, add the same packages. On BigQuery, that is `--with 'google-cloud-bigquery>=3,<4'`. On Fabric, it is `--with 'mssql-python==1.18.0' --with 'azure-identity==1.27.0'`.

On BigQuery, you can run the build on your own machine. Log in with your Google Application Default Credentials. Then set `SCAFFOLD_PR` to the number of an open pull request, and run the target. The build then bills your CI project. A local run creates the pull request datasets under your own account, and the nightly sweep cannot drop them. The build prints a note about this. Drop them with `make scaffold-dbt-cleanup` and the same `SCAFFOLD_PR`. If you run the build locally before CI builds the same pull request, CI cannot use your datasets and fails with a 403. Drop your datasets first.

On Fabric, the build runs only in CI. Cleanup and the sweep can run on your machine after `az login`. See [The CI identity on Fabric](#the-ci-identity-on-fabric).

### Cleanup and the sweep

When a pull request closes, the warehouse workflow drops its schemas. If dbt wrote the schema `<ci schema>_dbt_test__audit`, the cleanup drops it too. A pull request that GitHub cannot merge, or a cancelled run, can leave schemas, and the nightly sweep drops them.

The sweep runs at 04:41 UTC, and you can also start it by hand. It lists the open pull requests and drops the schemas of every other pull request. If the list has 1000 or more open pull requests, the sweep drops nothing and fails, because the list can be incomplete. If the cleanup or the sweep cannot drop a schema, it names the schema, drops the others, and fails. A BigQuery dataset from a local run is an example.

### Turn the billed tier on

At adopt, `/scaffold:adopt` asks once whether to turn the billed tier on, for BigQuery or Fabric. Then it asks the answers of the adapter. Add-pack takes the same answers. In a repository that already has the dbt pack, `/scaffold:update-project` turns it on. The script is `scaffold.py update --dest . --answers <file>`, without `--add-pack`. These are the steps:

1. Write the answers to a JSON file outside the repository: six on BigQuery (five on editions), five on Fabric.
2. Run `scaffold.py update --dest . --answers <file> --dry-run`.
3. Read the plan. It lists the two new workflows, `scripts/scaffold/dbt_warehouse.py` and the egress record. On Fabric, it also lists the risk record. It can also list an `edit` line for the pre-commit `exclude`.
4. Run the same command without `--dry-run`.
5. Review the branch, and commit it.
6. Grant the CI identity its rights. See [The CI identity on BigQuery](#the-ci-identity-on-bigquery) or [The CI identity on Fabric](#the-ci-identity-on-fabric). On Fabric, this includes the DENY.
7. Set the repository variables. On BigQuery, set `SCAFFOLD_WIF_PROVIDER`. On Fabric, set `SCAFFOLD_FABRIC_TENANT_ID` and `SCAFFOLD_FABRIC_CLIENT_ID`.
8. On Fabric only. Accept the risk record. See [The Fabric CI risk record](#the-fabric-ci-risk-record).
9. For a sqlfluff team only. If the answers change `dbt_adapter`, set `dialect` in your `.sqlfluff` to the new adapter. The update does not change that file, because your team owns it.

The run creates the branch `scaffold-update-<YYYYMMDD-HHMM>`. Copier renders the files of the billed tier: the two workflows, `scripts/scaffold/dbt_warehouse.py` and the new targets in `scaffold.mk`. Then the script writes the warehouse egress record `<decisions_dir>/NNNN-scaffold-warehouse-egress.md`, with the status "proposed". On Fabric, it then writes the Fabric CI risk record `<decisions_dir>/NNNN-scaffold-fabric-ci-risk.md`, also with the status "proposed". The run does not repeat the one-time steps of the pack: no rebaseline, no seed files, no bouncer baselines and no add-pack record. It refreshes the pre-commit `exclude` as add-pack does.

The checks, the rollback and exit 0, 1 and 2 are those of add-pack. Exit 3 means only that the egress record or the risk record was not written. It prints no list of steps left, and the message names how to leave the branch.

A repository without the dbt pack is refused with `this repository has no dbt pack: add it with --add-pack dbt`. The change mode takes only the answers of the billed tier, for BigQuery and for Fabric, and `dbt_adapter`, `dbt_adapter_version`, `dbt_version` and `dbt_lint_hook`. Any other answer in the file is refused, because other dbt answers need the one-time steps of the pack.

While the billed tier is on, a run that changes `dbt_adapter` is refused with `this run changes dbt_adapter while the billed tier is on: run make scaffold-dbt-cleanup for each open pull request, turn the billed tier off with dbt_billed_tier false, change dbt_adapter, then turn the tier on in a second run`. Run the cleanup first, because the sweep keeps the schemas of open pull requests. A `copier update` with a new `dbt_adapter` gets past this refusal. Then the guard and the build stop with `the newest egress record (<path>) is for <old>, not <new>: turn the billed tier off and on again to write the records for <new>`.

On BigQuery, the egress record names the CI identity and its two grants, the pull request datasets and the cost limit. On Fabric, it names the CI app, its role, the DENY, the pull request schemas, the timeout and the shared capacity. It names the data paths for the team to check, for example a warehouse error message in the workflow log that shows rows. It also names the open decision: whether `scaffold-dbt-warehouse` becomes a required status check. On Fabric, make it required only after the team accepts the risk record. See [The Fabric CI risk record](#the-fabric-ci-risk-record).

The billed tier adds three rules to the constitution:

- The billed build writes only into the pull request's own schemas. `make scaffold-dbt-guard` enforces it.
- Every billed CI run has a cost limit. On BigQuery on-demand billing, `make scaffold-dbt-guard` checks `maximum_bytes_billed`. On Fabric, it checks `fabric_query_timeout`. On BigQuery editions, review enforces the rule.
- A built table is never empty unless it declares why. `make scaffold-dbt-warehouse` enforces it.

## dbt platform orchestration

With `orchestration: platform`, dbt platform runs the dbt jobs, and the repository keeps them as code. The pack uses dbt-jobs-as-code for this, at the version in `template/pins.yml`. It is new in v0.4.2, and it is optional. The decisions behind it are in [decision 0010](../decisions/0010-v0.4.2-dbt-platform.md).

The platform adds these parts:

- The jobs step of the free gate `scaffold-dbt-audit`. See [scaffold-dbt-audit](#scaffold-dbt-audit).
- The workflow `.github/workflows/scaffold-dbt-jobs.yml`.
- The script `scripts/scaffold/dbt_jobs.py`, with two targets.
- Two rules in the constitution.
- The platform egress record `<decisions_dir>/NNNN-scaffold-platform-egress.md`.

### What it does

Each dbt project keeps its platform jobs in `jobs/*.yml`, in the project folder. A project without a `jobs/` folder has no platform jobs, and the scaffold skips it.

- On each pull request, the workflow runs `dbt-jobs-as-code plan` for each project with a `jobs/` folder. It writes the result as one comment on the pull request. Each new push changes the same comment.
- After the merge, `dbt-jobs-as-code sync` applies `jobs/*.yml` to the platform. With `dbt_jobs_sync: workflow`, the sync job of the workflow runs it on the push to the base branch. With `manual`, a person runs `make scaffold-dbt-jobs-sync`.
- Every `plan` and `sync` call has `-l` (`--limit-projects-envs-to-yml`). So a run changes only the dbt projects and the environments that the YAML names. See [One jobs source for each environment](#one-jobs-source-for-each-environment).
- The tools call `https://<dbt_platform_host>`, never the default `cloud.getdbt.com`.

sync changes only the jobs whose name on the platform ends in `[[identifier]]`. A job that a person made in the platform UI, without `[[…]]` in its name, never changes.

The scaffold renders no job. The billed build runs in the platform's own CI job, and your team defines that job in `jobs/*.yml`. See [An example `jobs/jobs.yml`](#an-example-jobsjobsyml).

The comment has one row for each change, with deletions first. A row shows these items:

- The action: DELETE, CREATE or UPDATE.
- The type: a job or an environment variable overwrite.
- The identifier, the project id and the environment id.
- For a job update, the changed field paths, for example `settings.threads`.

The comment never shows a value, for jobs or for environment variables. dbt masks the value of a `DBT_ENV_SECRET_` variable as `**********` in the API (tested on 2026-10-07). So a read-only token cannot read a secret through the plan.

If the plan fails, the comment has the title `dbt platform jobs: the plan failed`, and it shows no changes. So an older plan does not stay on the pull request. Two cases are different:

- If the checkout or the setup of uv fails, no new report exists.
- If the plan job times out, the plan script wrote a failure report first. But GitHub cancels a job that times out, and the comment step runs only `if: !cancelled()`. So the comment step does not run. This is an inference from GitHub's documented behavior, not a test.

In both cases the old comment stays, and the plan job is red. Read the red job, not the old comment.

If no dbt project has a `jobs/` folder, the comment says "No dbt project has a `jobs/` folder.", and the plan needs no token.

A pull request from a fork or from Dependabot gets no token. For such a pull request, the workflow skips the plan and prints `scaffold-dbt-jobs: plan skipped, because a pull request from a fork or from Dependabot gets no dbt platform token`. The free gates in `scaffold-ci.yml` still run.

The platform adds two rules to the constitution:

- Jobs change only through `jobs/*.yml` and sync. A job that someone edits in the dbt platform UI changes back on the next sync. Review enforces it.
- Every jobs file is valid and declares at least one job. No job sets a `DBT_ENV_SECRET_` variable. `make scaffold-dbt-audit` enforces it.

### One jobs source for each environment

`-l` limits a run by dbt project and environment, not by repository. A jobs source is one `jobs/` folder in one repository. Give each dbt environment exactly one jobs source. If two repositories, or two `jobs/` folders, sync to the same dbt environment, each sync deletes the jobs of the other source. The plan of each source shows the jobs of the other source as DELETE rows. If both sources use the same job identifier, the plan shows an UPDATE row instead.

### The answers

The platform adds three answers. The scaffold asks them only with `orchestration: platform`. Adopt, add-pack and `update --answers` check these rules before any write, and copier checks them on each update:

- `dbt_platform_plan` must be `starter` or `enterprise`. The Developer plan has no API, so the scaffold refuses it: `dbt_platform_plan must be starter or enterprise (the Developer plan has no API)`.
- `dbt_platform_host` is the host of your access URL, for example `ab123.us1.dbt.com`. It is a lower-case host name with at least one dot. It has no scheme, no path, no port and no trailing dot. Any other value fails with `dbt_platform_host must be a lower-case host name such as ab123.us1.dbt.com, without https:// or a path`.
- `dbt_jobs_sync` is `workflow` or `manual`. The default is `manual`. Copier refuses any other value with its own line, for example `Invalid choice for 'dbt_jobs_sync': 'nightly' is not in ['workflow', 'manual']`. `orchestration` gets the same kind of line.

The host has no default, because dbt-jobs-as-code calls `https://cloud.getdbt.com` by default. dbt Labs turns off the `getdbt.com` URLs on 2027-02-03. So the scaffold refuses a `getdbt.com` host with `dbt_platform_host <host> is a getdbt.com address, which dbt Labs turns off on 2027-02-03: use the access URL in your account settings, for example ab123.us1.dbt.com`.

Three rules join the platform to other answers:

- The Starter plan allows one dbt project. With more than one folder in `dbt_projects`, the scaffold refuses Starter: `dbt platform Starter allows one project, and dbt_projects lists <n>: use Enterprise, or one dbt project`.
- The platform excludes the billed tier. Under the platform, the billed build runs in the platform's own CI job. The message is `orchestration platform runs the billed build in the dbt platform's own CI job: answer dbt_billed_tier false`.
- The platform excludes dbt mesh in this release. A project with cross-project refs gets `orchestration platform does not support dbt mesh (cross-project refs) in this release: the free gates need a dbt platform token in GitHub to resolve the upstream projects. Use orchestration self-hosted, engine v1 and dbt-loom`.

Under the platform, `engine` and `dbt_version` name the dbt that the free gates parse with. The environments on the platform choose their own dbt version.

Here is a file with the four answers, for one dbt project on the Starter plan:

```json
{
  "orchestration": "platform",
  "dbt_platform_plan": "starter",
  "dbt_platform_host": "ab123.us1.dbt.com",
  "dbt_jobs_sync": "workflow"
}
```

### Tokens

The workflow uses two tokens. The plan token reads. The sync token changes jobs. The token kind depends on the plan:

| Plan | Plan token | Sync token |
|---|---|---|
| Starter | A personal access token of a user with a Read-only license (not tested) | A personal access token of a user with a Developer license (Owner or Member group) |
| Enterprise | A service token with the Job Viewer permission set, for the projects in `jobs/*.yml` (not tested) | A service token with the Job Admin permission set, for the same projects |

On Starter, both tokens are personal, because Starter service tokens serve only the Semantic Layer.

A personal access token runs the plan and the sync on Enterprise (tested on 2026-10-07 on a partner account). Two tokens in the table are not tested: the Job Viewer service token, and the Starter token of a Read-only license. The Starter plan path as a whole is not tested. These rows come from the permission tables in the dbt docs, so they are inferences. If a read-only token fails the plan, the plan comment says that the plan failed.

Where each token lives:

- The plan token is the repository secret `DBT_API_KEY_READONLY`. The plan step gives it to the tool as `DBT_API_KEY`. Every pull request job of the repository can read a repository secret, because an environment cannot fence a pull request job. So this token must have read rights only.
- With `dbt_jobs_sync: workflow`, the sync token is the secret `DBT_API_KEY` of the environment `scaffold-dbt-jobs`. Only the sync job, on a push to the base branch, uses it.
- With `manual`, the sync token is not in GitHub. The person who runs the sync exports it as `DBT_API_KEY` in the shell.

On Starter, the tokens belong to people. When their owner leaves the team or loses the license, the tokens stop working, and the plan and the sync fail. Name the owners in the egress record, and make new tokens before an owner leaves.

dbt platform documents no expiry for these tokens. Rotate them on a team calendar: make a new token, change the secret, then delete the old token.

The run that turns the platform on writes the egress record `<decisions_dir>/NNNN-scaffold-platform-egress.md`, with the status "proposed". It names the tokens, the data paths for the team to check, and the open decisions. One open decision is whether `scaffold-dbt-jobs` becomes a required status check. The scaffold writes this record once. A later change of `dbt_platform_plan` or `dbt_jobs_sync` writes no new record. Then edit the record by hand, so it names the new tokens and the new sync path.

### Turn the platform on

1. Run `/scaffold:update-project` with the four platform answers. This is the change mode, `scaffold.py update --dest . --answers <file>`. At adopt, `/scaffold:adopt` takes the same answers. Review the branch, and commit it.
2. Add the repository secret `DBT_API_KEY_READONLY` with the plan token.
3. If `dbt_jobs_sync` is `workflow`, set up the GitHub environment `scaffold-dbt-jobs` before the first push to the base branch. Do these steps in this order:
   1. Create the environment on the Environments page of the repository in GitHub.
   2. Add a deployment branch rule for the base branch, for example `main`. Under Deployment branches, choose Selected branches, and add the base branch.
   3. Then add the environment secret `DBT_API_KEY` with the sync token.

   Do not skip the first two steps. If the environment does not exist, GitHub creates it on the first workflow run that names it. That environment has no branch rule and no protection rules (tested on 2026-10-07). A workflow on any branch can read a secret in an environment without a branch rule. So a branch author can then add a job that reads the sync token.
4. In each dbt project with platform jobs, add `jobs/jobs.yml`. Start from the example below, with your own ids.

   The key of each job under `jobs:` is its identifier. sync adds ` [[identifier]]` to the job's name on the platform. If you also end the name in the YAML with `[[identifier]]`, as the example does, use the same identifier as the key. A `[[…]]` in the name replaces the key as the identifier. If the two differ, the plan sees a new job under the key and a deletion of the other identifier. So each sync can delete the job and create it again, with a new job id. This is an inference from the source of dbt-jobs-as-code 1.21.0, not a test.
5. Open a pull request. `scaffold-ci` runs the jobs step of the audit. The plan comment shows each new job as a CREATE row.
6. Merge. With `workflow`, the sync job applies the jobs. With `manual`, run `make scaffold-dbt-jobs-sync` on the base branch, with `DBT_API_KEY` set to a token with job admin rights.

Read the first plan comment with care. A job on the platform that already has `[[…]]` in its name, in a project and an environment that the YAML names, is in scope. If `jobs/*.yml` does not declare its identifier, the plan shows it as DELETE, and sync deletes it.

### An example `jobs/jobs.yml`

This file declares a nightly job and the platform's CI job for pull requests. The ids are examples: use the ids of your account, project and environments.

```yaml
jobs:
  nightly:
    account_id: 12345
    project_id: 67890
    environment_id: 111
    name: Nightly build [[nightly]]
    settings:
      threads: 4
      target_name: prod
    execute_steps:
      - dbt build
    generate_docs: false
    run_generate_sources: false
    triggers:
      github_webhook: false
      git_provider_webhook: false
      schedule: true
      on_merge: false
    schedule:
      cron: "0 6 * * *"
  ci:
    account_id: 12345
    project_id: 67890
    environment_id: 222
    name: Pull request CI [[ci]]
    job_type: ci
    settings:
      threads: 4
      target_name: ci
    execute_steps:
      - dbt build --select state:modified+
    deferring_environment_id: 111
    generate_docs: false
    run_generate_sources: false
    triggers:
      github_webhook: true
      git_provider_webhook: false
      schedule: false
      on_merge: false
```

The CI job runs on each pull request, through the dbt GitHub App. It builds the changed models and their children in the schema `dbt_cloud_pr_<job_id>_<pr_id>`, and it defers to the environment in `deferring_environment_id`. When the pull request closes, dbt drops that schema. A CI job needs no `schedule`.

Two facts of the platform apply to the CI job:

- When one pull request opens, the platform runs the CI job of every dbt project that is connected to the repository. In a repository with several projects, each pull request runs the CI job of each project.
- A custom `generate_schema_name` macro must keep the `dbt_cloud_pr_` prefix. Without the prefix, dbt does not always drop the pull request schema.

Two facts of the platform apply to every job:

- A job with every trigger off must state `job_type: other`. dbt stores such a job as `other`. If the YAML has no `job_type`, the tool fills in `scheduled`. Without `job_type: other`, every plan shows a false UPDATE of `job_type`, and every sync writes it again (tested on 2026-10-07).
- A job never sets a `DBT_ENV_SECRET_` variable in `custom_environment_variables`. dbt masks the current value as `**********`, so the tool never sees a match. Every plan then shows an UPDATE, every sync writes the variable again, and the value sits in git (tested on 2026-10-07). The audit refuses such a job, for example `.: jobs/jobs.yml: job nightly sets the secret DBT_ENV_SECRET_KEY: set secret values in the dbt platform, not in jobs YAML (the platform masks them, so every plan shows a change)`. Set the secret value in the platform UI, at project or environment level.

### Targets of the platform

| Target | What it does |
|---|---|
| `scaffold-dbt-jobs-plan` | Shows what sync changes on the platform, as markdown. It writes the report to the file in `SCAFFOLD_REPORT`. When `SCAFFOLD_REPORT` is empty, it prints the report. It needs a read-only `DBT_API_KEY`. |
| `scaffold-dbt-jobs-sync` | Applies `jobs/*.yml` to dbt platform. It needs a `DBT_API_KEY` with job admin rights. |

Neither target is part of `make scaffold-ci`, because both need a token. Each project without a `jobs/` folder gets a skip line, for example `scaffold-dbt-jobs-plan: <project>: no jobs/ folder; skipped`. Without a token, the targets fail with one of these lines:

- `scaffold-dbt-jobs-plan: DBT_API_KEY is empty: set it from the repository secret DBT_API_KEY_READONLY (see the dbt platform egress record)`
- `scaffold-dbt-jobs-sync: DBT_API_KEY is empty: set it from the secret DBT_API_KEY of the environment scaffold-dbt-jobs, or export a token with job admin rights for a manual sync`

A failed sync prints `<project>: dbt-jobs-as-code sync failed (exit <code>); its log is above. A sync that stops can leave some jobs changed: fix the cause, then run it again`. Read the log of the tool, fix the cause, and run the sync again.

To see the plan on your own machine, export `DBT_API_KEY` with a read-only token, and run `make scaffold-dbt-jobs-plan`. Never write a token into a file in the repository.

### Not in this release

- dbt platform orchestration with dbt mesh (cross-project refs). See the FAQ.
- Jinja jobs files with `--vars-yml`. `validate` refuses a Jinja jobs file without `--vars-yml`, so such a file fails the audit.
- Deletions of a whole environment (`-p` and `-e`). When you remove the last job of an environment from `jobs/*.yml`, `-l` no longer names that environment, and sync does not delete its jobs. Delete them in the platform UI.
- A list of the jobs on the platform that already have `[[…]]` in their name, at adopt. Check the first plan comment instead.
- A check on the platform of `generate_schema_name`. Keep the `dbt_cloud_pr_` prefix yourself.

## FAQ

### Why does lint run sqlfmt in one repository and sqlfluff in another?

The lint gate follows the formatter that your team already uses. A repository has one style authority. Two formatters on the same lines can disagree, and then each one undoes the other. sqlfmt does not render Jinja, so package macros do not break it.

### Why does the gate use my dbt-bouncer version? What happens with a version that is too old?

The gate uses the team's pin so that the checks and the team's own runs agree. Custom checks in `dbt-bouncer.yml` can also depend on one version. The pack needs dbt-bouncer 4.0.0 or later, because 4.0.0 is the first release with `baseline` and `run --baseline`. Without a baseline, old debt fails every pull request. So adopt and add-pack refuse an older pin before any change. The message names the minimum version. Upgrade the team's pin, commit it, and run the command again.

### Why does the first run need network?

`uvx` downloads each pinned tool on its first use. If declared packages are not installed, `dbt parse` refuses to run. `dbt deps` contacts `hub.getdbt.com`, also with a lock. Later runs use the uv cache and `dbt_packages/`.

The billed tier's guard and build parse the base branch in a git worktree. When the package files there are the same as in your branch, they reuse your `dbt_packages/` and run no `dbt deps`. A project without packages runs offline after the tools are cached. If `dbt deps` fails, the gate says so: `dbt deps failed (exit <code>); the first run needs network (hub.getdbt.com)`.

### Why are package macros not linted under sqlfluff?

The jinja templater cannot resolve a package macro such as `dbt_utils.generate_surrogate_key`. The dbt templater can, but it needs a warehouse connection, so it is not free. So the gate runs sqlfluff with `--ignore templating`. A file that fails only on a package macro is then not reported. The other rules still run on the rest of the file. A team `.sqlfluff` on the dbt templater needs no change: the gate ignores templating errors itself, and your `.sqlfluff` keeps its templater.

### Can I start a new dbt project?

Not yet. `scaffold.py new` with the dbt pack exits with `new dbt projects: not yet; adopt an existing dbt repo`. Create the dbt project first, commit it, and then run `/scaffold:adopt`.

### Does it work with Bitbucket Pipelines?

`make scaffold-ci` runs in any CI system that has `uv`, `git` and `make`. The scaffold renders GitHub Actions workflows only: `scaffold-ci.yml` and `scaffold-dbt-deps.yml`. The billed tier adds `scaffold-dbt-warehouse.yml` and `scaffold-dbt-sweep.yml`. dbt platform orchestration adds `scaffold-dbt-jobs.yml`. For another CI system, call `make scaffold-ci` from your own pipeline. You then set up the rest yourself. This includes the weekly package upgrade and the `dbt_packages/` cache. It also includes the billed build, the cleanup, the sweep, the plan comment and the sync of the platform jobs.

### What do the free gates not prove?

They do not prove that the data is correct. No free gate runs a model or reads a row. A dbt test, a column type and an empty table all need the warehouse. The optional billed tier builds the changed models in the warehouse for each pull request. See [The billed tier](#the-billed-tier).

### A dbt-core upgrade fails to resolve. Why?

Some adapters accept only a narrow range of dbt-core versions. For example, dbt-databricks 1.12.6 refuses dbt-core 1.12.7, and dbt-databricks 1.13.1 accepts it. So a dbt-core upgrade can need an adapter upgrade in the same change. Adopt and add-pack check this before any write, and refuse a pair that does not install. The scaffold's own end-to-end tests run dbt-core 1.12.7 with adapters that include dbt-databricks 1.13.1 and dbt-postgres 1.11.0.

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
copier update -a .copier-answers.scaffold.yml --trust --defaults --vcs-ref v<version> -d engine=v2-oss -d dbt_version=2.0.11 -d dbt_adapter_version=
```

`v<version>` is the template release of your project, the `_commit` value in `.copier-answers.scaffold.yml`. `--vcs-ref` keeps that template version, so the pull request holds only the engine switch. This run has no preview and no rollback (decision 0008, A36). Copier refuses a tree with uncommitted changes, so commit your work first. The engine keys in `dbt.yml` then change with the answers.

Then run `dbt deps` with the new engine, and commit the lock that it writes, in the same pull request. dbt-core and dbt-oss write the lock in different forms for the same package versions. The guard and the build parse the base branch with the engine of your branch. In that worktree, they accept the lock that the new engine writes, because the worktree is thrown away after the parse. The lock checks of your branch stay as they are.

### Can I use Databricks, Snowflake or Fabric?

Fabric, yes. Since v0.5.0, the billed tier supports Fabric Data Warehouse, on engine v1 with dbt-fabric 1.12.0 or later. See [The CI identity on Fabric](#the-ci-identity-on-fabric) and decision 0012.

Databricks and Snowflake, not yet for the billed tier. The free gates work on these adapters. The billed tier refuses them with `the billed tier supports bigquery and fabric in this release (duckdb for tests), not <adapter>`. A later release adds one adapter at a time, after a test account exists for it (decision 0008-4).

### Can I use the billed tier with dbt Mesh?

Not in this release. Adopt, add-pack and `update --answers` refuse the billed tier for a project with cross-project refs. The free gates still run.

If a project gets cross-project refs after the billed tier is on, the guard skips with the note `scaffold-dbt-guard: <project>: skipped: the billed tier does not support dbt mesh (cross-project refs) in this release`. The guard prints one line for each project. Each other project gets the line `scaffold-dbt-guard: <project>: skipped, because another project in this repository uses dbt mesh`. So `make scaffold-ci` still passes. The build refuses with `<project>: the billed tier does not support dbt mesh (cross-project refs) in this release: the free gates still run`.

### `uvx` fails to install dbt on my machine. Why?

Without a pin, `uvx` takes the first Python that it finds. On some machines that is a very new Python, for example 3.14. Some dependencies of dbt have no wheels for it yet, so the install fails to resolve. Since v0.4.1, every dbt tool and every dbt script of the pack runs on Python 3.12 (`uvx --python 3.12` and `uv run --python 3.12`). On an older release, set `UV_PYTHON=3.12` in your shell, and run the command again.

### Can I use dbt platform orchestration with dbt Mesh?

No, not in v0.4.2. Adopt, add-pack and `update --answers` refuse the platform for a project with cross-project refs. Under the platform, dbt-loom reads the upstream manifests from the dbt platform API. So the free gates in `scaffold-ci.yml` need a dbt platform token in GitHub. A pull request from a fork gets no secrets, so its free gates turn red.

Also, the Starter plan allows one project, and cross-project refs need the Enterprise plan. A later release can solve this. Until then, use `orchestration: self-hosted`, engine v1 and dbt-loom.

### My repository is private on GitHub Free. Can sync run in a workflow?

No. On GitHub Free, a private repository has no environments, so it has no environment secrets and no branch rules. The sync token needs both. Answer `dbt_jobs_sync: manual`. After each merge, a person runs `make scaffold-dbt-jobs-sync` with a token with job admin rights. The plan comment works on GitHub Free, because it uses a repository secret.

### How do I switch from the billed tier to the platform?

In two runs. One run that turns the billed tier off and the platform on is refused, with this message: `this run turns the billed tier off and the platform on: copier then deletes the nightly sweep, and the pull request datasets stay. Close the open pull requests, run the sweep (gh workflow run scaffold-dbt-sweep.yml), turn the billed tier off with dbt_billed_tier false, then turn the platform on in a second run`. Do these steps:

1. Close or merge the open pull requests. Their schemas then belong to closed pull requests.
2. Run the sweep: `gh workflow run scaffold-dbt-sweep.yml`. Wait until it passes.
3. Run `/scaffold:update-project` with `dbt_billed_tier: false`, and merge the branch.
4. Run `/scaffold:update-project` with the four platform answers. See [Turn the platform on](#turn-the-platform-on).

### Why does the plan comment show no values?

The plan of dbt-jobs-as-code holds the current value of each field that changes. For an environment variable overwrite, it holds the value on the platform, and that value can be a secret. dbt masks a `DBT_ENV_SECRET_` value as `**********` (tested on 2026-10-07), but other variables show their value. A pull request comment is visible to every reader of the repository. So the comment shows the names and the field paths only. To see the values, read the jobs YAML and the platform UI.

### Another bot comment on my pull request was replaced. Why?

The plan job posts its comment with `gh pr comment --edit-last --create-if-none`. `--edit-last` edits the last comment of the same author, `github-actions[bot]`, on the pull request. No other scaffold workflow comments on pull requests. If one of your own workflows comments with `GITHUB_TOKEN` too, the plan can replace that comment. Post your own comments with another identity, for example a GitHub App token.

### What happens to my platform jobs when the dbt trial ends?

Not tested. The probes ran on an Enterprise account, not on a trial. After the 14-day trial, an account that does not upgrade moves to the Developer plan. The Developer plan has no API. So the expected result is that the plan and the sync fail. This is an inference from the dbt docs, not a test.

### How do I switch from the platform back to self-hosted?

Run `/scaffold:update-project` with `{"orchestration": "self-hosted"}`. Copier then removes `.github/workflows/scaffold-dbt-jobs.yml` and `scripts/scaffold/dbt_jobs.py`, and the two platform targets. The audit no longer checks `jobs/*.yml`. The jobs stay in dbt platform, and nothing syncs them any more. Delete them in the platform UI, or keep them and edit them there. The `jobs/` folders and the platform egress record stay in the repository, because the team owns them. Remove the platform secrets and the environment `scaffold-dbt-jobs` in GitHub.

### Can I use `make scaffold-mutate` without a committed dbt profile?

Yes. If your profile is in `~/.dbt`, you need no extra step. If you have no profile there, add this to your own `Makefile`. It writes a profile into a temporary folder before each run. `ci/profiles.yml` stands for your own source. Replace the `cp` line with the command that writes your profile. Point the profile at a development target or at test data.

```make
ifneq (,$(filter scaffold-mutate,$(MAKECMDGOALS)))
override DBT_PROFILES_DIR := $(shell mktemp -d)
override DBT_ENGINE_PROFILES_DIR := $(DBT_PROFILES_DIR)
export DBT_PROFILES_DIR DBT_ENGINE_PROFILES_DIR
.PHONY: mutate-profile
scaffold-mutate: mutate-profile
mutate-profile:
	@cp ci/profiles.yml "$(DBT_PROFILES_DIR)/"
endif
```

- `override` wins over a value from the shell or the command line. So the test runs of the helper do not use a profile from outside.
- A `dbt build ... --empty` command from a `hint:` line runs outside make. Set both variables yourself before you run it.
- Each run leaves its temporary folder behind, with the profile and any password in it.
