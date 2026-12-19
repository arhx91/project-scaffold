# project-scaffold

project-scaffold sets up a software project with quality checks that work from the first commit. It is for people who maintain a project for weeks or longer: alone, for a client team, or with an AI agent that writes much of the code. It works in Claude Code, and the checks also run without it.

To start:

1. Install the plugin in Claude Code. See [Install and update the plugin](#install-and-update-the-plugin).
2. For a new Python project, run `/scaffold:new-project`. For a repository that already exists, run `/scaffold:adopt`.
3. After you install a new plugin release, run `/scaffold:update-project` in each project.

The project has two parts in one git repository:

- A Claude Code plugin named `scaffold`. It gives you three commands: `/scaffold:new-project`, `/scaffold:adopt` and `/scaffold:update-project`.
- A copier template. Copier is a tool that renders a project from a template and later merges template changes into that project.

The same repository is also the plugin marketplace `arhx91-scaffold`. Claude Code installs the plugin from it.

This release (v0.9.3) ships the core, the Python pack and the dbt pack. A pack adds the tools of one stack. You can adopt the core into an existing repository. The Python pack is for new projects only. The dbt pack is for existing dbt repositories only: add it at adopt, or later with `/scaffold:update-project`.

Pack guides: [Python](docs/packs/python.md), [dbt](docs/packs/dbt.md).

## Why this project exists

A rule that lives only as text gets forgotten. "Always write a test" in a README or in `CLAUDE.md` is advice. An agent or a person can skip it, and nothing tells you. This scaffold turns such rules into mechanisms. A mechanism is a check that fails on its own, for example a `make` target that turns red.

An example: many projects have the rule "every lint suppression must explain itself". In this scaffold, the rule is also a check. If a file contains a bare suppression comment, `make scaffold-guard` fails:

```text
$ make scaffold-guard
GUARD: src/demo/sync.py:14: suppression without why:/until:
review-only rules: 6
make: *** [scaffold-guard] Error 1
```

The fix is a reason (`why:`) and an end condition (`until:`) on the same line:

```python
except Exception:  # noqa: BLE001  why: the vendor SDK raises bare Exception  until: SDK 3.0 (issue #42)
```

The practices come from a study of a colleague's repository. The design spec lists the decisions. It is kept outside this repository.

## When to use it

The checks cost setup time and some friction on every commit. That cost pays back in three cases: the project lives for weeks or longer, another person inherits it, or an agent writes much of the code.

| Situation | Use the scaffold? | Why |
|---|---|---|
| A new Python tool, CLI, service or LLM backend that you will maintain | Yes, `audience: personal` | You get the full agent layer, the personal review skill and every gate from the first commit. |
| A new Python repository for a client, and the client team will inherit it | Yes, `audience: client` | The client gets the core, which works without Claude Code. The agent layer (`CLAUDE.md` and `.claude/`) is optional, and personal rules never enter the repository. |
| A client repository that you build with Claude Code, but the client does not use it | Yes, `client` with `agent_layer: yes` and `personal_overlay: yes` | You keep your review skill on your machine, and git ignores it. |
| A project where an agent writes most of the code | Yes, with the agent layer on and `claude_commits: never` or `ask` | The guard, the isolated reviewer and the commit permission catch much of what an agent skips. The commit permission is not a lock. It covers `git commit` and the usual other ways to make a commit. Other spellings stay open. Examples are `git pull` (it can make a merge commit), a full path to git and a script that runs git. |
| An experiment that you expect to grow into a tool | Yes, at the start | The gates are cheapest on the first commit. |
| An existing repository | Yes, with /scaffold:adopt | You get the constitution, the guard, the isolated reviewer, the decision ledger and the secret scan. Your Makefile targets, your CI and your files outside the scaffold blocks do not change. The Python pack cannot be adopted in this release. |
| An existing dbt project | Yes, with /scaffold:adopt and the dbt pack | You get four free dbt gates: lint, typecheck, test and audit. They need no warehouse and no credentials. A baseline holds today's debt, so the gates judge only what changes after adoption. When your `uv.lock` locks dbt, the gates run the dbt versions of the lock ([which dbt the gates run](docs/packs/dbt.md#which-dbt-the-gates-run)). Optional: a billed tier on BigQuery or Fabric that builds the changed models of each pull request ([the billed tier](docs/packs/dbt.md#the-billed-tier)). Or: your dbt platform jobs as code in `jobs/*.yml`, with a plan comment on each pull request ([dbt platform orchestration](docs/packs/dbt.md#dbt-platform-orchestration)). See [docs/packs/dbt.md](docs/packs/dbt.md). |
| A new dbt project, or a TypeScript or Next.js app | Not yet | Create the dbt project first, then adopt it with the dbt pack. |
| A one-off script, a notebook or a spike of a few hours | No | The gates cost more than they protect. For a script, put the dependencies inline and run it with `uv run --script`. |
| A client that requires its own template or CI standard | No, or only after agreement | The scaffold adds `scaffold-ci.yml` and `scaffold-*` targets next to the client's own. Agree on that first. |
| A machine without `uv`, `git` or `make`, for example a locked-down client laptop | No | These tools are prerequisites. On Windows, only inside WSL. |

Use `/scaffold:update-project` after you install a new plugin release. It brings a scaffolded or adopted project to the new template version. Start on your main branch with a clean, committed tree. The skill creates its update branch from the current commit. If you start on a feature branch, the update also carries the unmerged work of that branch.

## One shape: owned files, managed blocks, scaffold-* targets

New and adopted projects have the same shape. The scaffold never takes over a file that the team shares.

- The scaffold owns its own files. They have scaffold names or live in scaffold folders: `scaffold.mk`, `.github/workflows/scaffold-ci.yml`, `docs/scaffold/`, `scripts/scaffold/` and `.claude/agents/scaffold-reviewer.md`.
- In a shared file, such as the team's `Makefile`, the scaffold owns only a marked block. Here is the block in a team Makefile:

```make
# >>> scaffold:core >>>
-include scaffold.mk
# <<< scaffold:core <<<
```

- Every make target of the scaffold starts with `scaffold-`, and every make variable starts with `SCAFFOLD_`. Nothing collides with the team's own targets.

The team's `ci` target stays the team's. When the scaffold creates the Makefile of a new project, it adds `ci: scaffold-ci` as an alias, once. After that, the line is yours.

## What a new project gets

Every project gets six practices. The Python pack adds its tools: see [docs/packs/python.md](docs/packs/python.md).

### 1. A constitution in which every rule names its enforcement

`docs/scaffold/constitution.md` holds the template rules. `docs/scaffold/rules.project.md` holds your own rules. Each rule is one line under the `## Rules` heading. The line starts with `- **` and ends with `Enforced by:` and one of four references:

| Reference | Meaning | What `make scaffold-guard` requires |
|---|---|---|
| `test(<path>)` | A test file enforces the rule. | The file exists. |
| `gate(make <target>)` | A make target enforces the rule. | The target exists in `Makefile` or a top-level `*.mk` file. |
| `permission(<rule>)` | A Claude Code permission enforces the rule. | The rule is in `permissions.deny` or `permissions.ask` in `.claude/settings.json`. |
| `review` | Only a human or reviewer agent enforces the rule. | Nothing. The guard counts these and prints `review-only rules: N`. |

Example of a project rule:

```markdown
- **Every CLI command logs its start and end.** Without it, a failed run leaves no trace. Enforced by: test(tests/guards/test_cli_logging.py).
```

If the test file does not exist yet, `make scaffold-guard` fails with `GUARD: docs/scaffold/rules.project.md: test path missing: tests/guards/test_cli_logging.py`. The guard ignores a rule in another format, for example a line without `- **`. The count of review-only rules shows how much of the constitution depends on attention and not on a mechanism.

### 2. Guard tests and a type canary

A guard test protects a rule of the project, not a feature. `make scaffold-guard` runs `scripts/scaffold/guard.py`, which does seven things:

1. It makes sure that each rule reference resolves, as described above.
2. If `.review/evidence.md` exists, it makes sure that the file follows the evidence format (see practice 5). A pack can also check that each test id exists (`guard-evidence.lines`). The Python pack does this with pytest. An id that no pack knows fails. When the guard knows the base branch, each block must also name at least one test from a file that the change touches. The evidence file is local, so CI prints `evidence: not checked`.
3. It checks `docs/scaffold/slim-paths.lines` and prints the tier of the changed files, for example `tier: 3 slim, 2 full, 4 test`. Each changed file is a test, slim or full, and a test path wins over a slim path. Code in a slim path needs no mutation evidence. A line without `why:`, an empty reason or a pattern that git refuses fails the guard.
4. It makes sure that every suppression comment in a tracked or new file has `why:` and `until:` on the same line. The suppression comments are `noqa`, `type: ignore`, `ty: ignore` and `eslint-disable`. An `until:` that starts with a date (`YYYY-MM-DD`, or `YYYY-MM` for the month's last day) expires after that day (UTC), and the guard then fails. A value shaped like such a date that is no real date fails too. Any other `until:` names an event, and review checks it. A pack can add a stricter rule for its own file types (`guard-suppressions.lines`) and exempt its own paths (`guard-exempt.lines`). The Python pack exempts `tests/canary/`.
5. It fails on every conflict marker that a template update left.
6. It fails while `.review/mutate.lock` exists, with `a mutation is still applied in <file> (make scaffold-mutate-restore)`. `make scaffold-mutate` writes the lock with each break and removes it when it restores the file. A lock stays only after a kill or a refused restore. CI has no `.review/` folder, so CI never sees the lock.
7. It enforces the suppression baseline and its ratchet, described below.

In an existing repository, old bare suppressions fail the guard on the first day. So adopt writes a baseline, `.scaffold/guard.baseline`: one line per file, rule and suppressed line, with a count. The baseline works like this:

- A suppression above its count fails.
- Debt that you fixed or moved shows as a stale entry. `make scaffold-guard-prune` removes it. That command is the only one that shrinks the file.
- The ratchet: the guard compares the baseline with the baseline of a base commit. If the total grows, the guard fails. On a push to the base branch, CI passes the commit before the push (`--before`) as the base. Else the base is `origin/<base_branch>`, or the local base branch.
- If you rename a file with baselined debt, the debt shows as new at the new path. Give those lines `why:` and `until:`, then run `make scaffold-guard-prune`.

Put your own guard tests where your pack says (`tests/guards/` for Python).

The Python pack's type canary: [docs/packs/python.md](docs/packs/python.md#the-type-canary).

### 3. Gates from the first commit, behind one make interface

A gate is a make target that must pass. `make scaffold-ci` is the definition of done. It runs `scaffold-lint`, `scaffold-typecheck`, `scaffold-test`, `scaffold-guard` and `scaffold-audit`. CI (`.github/workflows/scaffold-ci.yml`) runs the same `make scaffold-ci`, so your laptop and GitHub Actions run the same gates. `make scaffold-help` lists every `scaffold-*` target that has a `## comment`. It does not list your own targets. The table shortens the descriptions:

| Target | What it does |
|---|---|
| `scaffold-ci` | Everything CI runs. In a new project, `ci` is an alias of it. |
| `scaffold-lint`, `scaffold-typecheck`, `scaffold-test` | Run that step for every pack. |
| `scaffold-audit` | `scaffold-core-audit` plus the audit of each pack. |
| `scaffold-help` | Lists the scaffold's targets. |
| `scaffold-guard` | Constitution, evidence, suppression, conflict-marker and mutation-lock guard. |
| `scaffold-hooks` | Installs the git pre-commit hooks. Run it once after cloning. |
| `scaffold-guard-baseline` | Creates `.scaffold/guard.baseline` once. Adopt runs it. |
| `scaffold-guard-prune` | Removes fixed debt from the baseline. |
| `scaffold-mutate` | Runs the breaks that `SCAFFOLD_MUTATE` names in `.review/mutations.md` and writes their evidence blocks. |
| `scaffold-mutate-restore` | Puts back a break that is still applied. |
| `scaffold-core-audit` | Secret scan of the working tree with gitleaks. |

Every pack has a real target for each of lint, typecheck, test and audit, or it lists the gate under `gates_na` in its `pack.yml`. For a listed gate, the scaffold generates a `scaffold-<pack>-<gate>-na` target that prints its reason and passes. It also adds a deliberate omission to the constitution. Without a pack, the core does the same for lint, typecheck and test (`scaffold-core-*-na`).

Every real gate first counts its input files and prints the count, for example `ruff: 42 files`. A gate with zero input files fails, because a gate that checked nothing is not green. A change that touches none of those files still passes.

The Python pack's targets: [docs/packs/python.md](docs/packs/python.md#targets).

The pre-commit hooks run only after you run `make scaffold-hooks`. On each commit, they run gitleaks plus the hooks of each pack.

The scaffold also adds its blocks to `.github/dependabot.yml` and `.github/PULL_REQUEST_TEMPLATE.md`. Dependabot proposes weekly bumps of the GitHub Actions and of the pre-commit hooks, except gitleaks. With the Python pack, it also bumps the uv packages, except ty and ruff. The pull request block has a checklist for mutation evidence, decision records and a green `make scaffold-ci`. If the team keeps its own pull request template in another place that GitHub reads (`docs/`, the root, another case of the name, or a `.txt` extension), adopt adds no `.github/PULL_REQUEST_TEMPLATE.md` and no block. GitHub shows one template only. If the team keeps a `PULL_REQUEST_TEMPLATE/` folder of templates, adopt also adds no file and no block. The team then picks a template with the `template` query parameter, so its set of templates stays as it is. The adoption record names the templates of the team.

### 4. A testing doctrine against false greens

A false green is a test that passes but does not prove that the code works. `docs/scaffold/testing.md` describes these defenses, among others:

- A mutation prediction. Before you trust a test, break the code on purpose and watch the test turn red. Then restore the code and watch it turn green. `make scaffold-mutate` runs this loop for you (see practice 5).
- A presence sibling. Every assertion that something is absent gets a second assertion that something is present. If the feature is broken or the input is empty, an absence test alone still passes.
- Broken fixtures are built in `tmp_path` inside the test and are never committed.

Example of a presence sibling:

```python
def test_password_is_masked():
    event = scrub_processor(frozenset({"password"}))(None, "info", {"password": "hunter2", "user": "alice"})
    assert "hunter2" not in event.values()  # absence
    assert event["password"] == "***"       # presence sibling: the key is still there, masked
```

### 5. A read-only reviewer, isolated by mechanism

The `/isolated-review` skill starts a reviewer agent (`scaffold-reviewer`) in a separate context. That agent can use only Read, Grep and Glob, so it cannot change your code. The skill is not named `/review`. Claude Code's built-in `/review` command always wins over a project skill with that name, so the scaffold uses `/isolated-review`.

The reviewer gets its input from `scripts/scaffold/review-diff.sh`. The script sends four things:

- The tier line of the guard, first, for example `tier: 3 slim, 2 full, 4 test`. If the guard call fails, the line is `tier: not computed (guard failed: <reason>)`, and the review goes on.
- The diff between your branch and its merge base with the base branch. The base branch is the `base_branch` answer, as `origin/<base_branch>` or as the local branch. If neither exists, the script prints `BASE UNRESOLVED: <base_branch>`, and the reviewer stops with `DO NOT SHIP`.
- Each new untracked file that git does not ignore.
- The evidence file `.review/evidence.md`. If the file is missing, the reviewer sees `NO EVIDENCE FILE`.

Before you ask for a review, add evidence for each new or changed test of code outside the slim paths (`docs/scaffold/slim-paths.lines`). Each break gets one block:

```markdown
### test: tests/test_orders.py::test_rejects_negative_amount
broken: removed the `amount < 0` check in src/demo/orders.py
red: FAILED tests/test_orders.py::test_rejects_negative_amount - DID NOT RAISE ValueError
```

You do not have to write the blocks by hand. Copy the breaks of the plan into `.review/mutations.md` and run `make scaffold-mutate SCAFFOLD_MUTATE=<name>`. For each break, the helper applies the break, runs the named tests, puts the original text back and runs the tests again. It writes the block only when every named test went red with the break and passed after the restore, and the guard accepts the block. Each pack adds the line that runs its tests to `scripts/scaffold/mutate-runner.lines`. A line in `docs/scaffold/mutate-runner.lines` wins over the pack lines for the ids that its pattern matches. A team adds its own runners there. `docs/scaffold/testing.md` gives the file format, the variables and the steps after a stopped run.

The guard accepts only `### test:`, `broken:`, `red:` and `superseded:` lines in `.review/evidence.md`. A block has one `broken:` line, at least one `red:` line and at most one `superseded:` line. If you copy several lines of red output, start each one with `red:`. Leave out empty lines. Copy each test id exactly as the test runner prints it, escapes included. Separate ids with commas. A comma inside `[...]` belongs to the id. When a fix round makes a block stale, add `superseded: <why>` to it, and the guard then checks only its keys. The reviewer compares the evidence with the diff and ends with a verdict. Personal projects also get `/isolated-review-personal`. It is a copy of the skill that git ignores, and it runs the reviewer on the Fable model.

### 6. A decision ledger and handover documents

An ADR (architecture decision record) is one short record per decision. The decisions folder holds them. The folder is the `decisions_dir` answer, and the default is `docs/decisions`. A reversed decision is marked as superseded and is not deleted, because later you need the reason for the reversal most. `docs/handovers/` holds notes that let a new session, or a new person, continue the work. Both folders have a `_template.md`.

Adopt and `/scaffold:new-project` write the first record, `<decisions_dir>/NNNN-adopt-project-scaffold.md`, with the status "proposed". It names the packs, the base branch, the baseline, and the open team decision about a required status check. A project from before v0.2.1 gets a migration record in its place on its next update.

## Install and update the plugin

Your machine needs `uv`, `git` and `make`. On Windows, work inside WSL: `scaffold.py` refuses native Windows.

Install the plugin in Claude Code:

```text
/plugin marketplace add arhx91/project-scaffold
/plugin install scaffold@arhx91-scaffold
```

If `/scaffold:new-project` does not show up after the install, run `/reload-plugins` or start a new Claude Code session.

While the repository is private, git needs HTTPS credentials for `github.com`. Run `gh auth setup-git` once. The marketplace can use SSH, but copier always fetches the `gh:` source over HTTPS.

To get a new plugin release, run:

```text
/plugin marketplace update arhx91-scaffold
/plugin update scaffold@arhx91-scaffold
```

The plugin version decides the template version. `/scaffold:new-project` and `/scaffold:adopt` render the template release `v<plugin version>`, and `/scaffold:update-project` updates to it. So with the plugin, a plugin update gives you a newer template. Two paths skip this rule on purpose: the `--ref` option of `scaffold.py`, and a manual `copier update`, which takes the newest release.

## `/scaffold:new-project` walkthrough

The skill asks you one question at a time. It writes your answers to a temporary JSON file and runs `scripts/scaffold.py new`. That script does these steps in order:

1. It makes sure that your answers are valid. If an answer is not valid (exit code 2), the skill asks again only the questions that the errors name. A new project needs at least one pack.
2. It makes sure that the template release `v<plugin version>` exists (`git ls-remote`). If the tag is missing or the remote cannot be reached, it stops with exit code 2 before it creates anything.
3. It makes sure that the destination is missing or empty. For an existing repository, use `/scaffold:adopt`.
4. It runs `git init` and the pack bootstrap (`uv init --package --bare`, `uv python pin`, an empty `src/<pkg>/__init__.py`).
5. It runs the same adopt step as `/scaffold:adopt`: the collision pre-check, then copier. Copier then adds the dependencies and writes the managed blocks.
6. If the project is personal, or if `personal_overlay` is yes, it writes the `/isolated-review-personal` skill.

`new` is all or nothing. If a step after `git init` fails, the script removes what it created and exits with code 2. The destination is then as it was before (missing or empty). If the script cannot remove everything, it prints "new rollback incomplete" and the paths to remove by hand.

| Question | What it decides |
|---|---|
| `project_name` | The display name. It gives the slug (lowercase, with spaces and `_` changed to `-`) and the Python package (the slug with `-` changed to `_`). The package must be a valid Python identifier: `demo proj` gives `demo_proj`. The script refuses leading digits, Python keywords, tabs and double spaces. |
| `packs` | The stack packs. For a new project, only `python` in this release. A new project needs at least one pack. |
| `audience` | `personal` or `client`. A client repository never receives personal rules. The render tests search every client render for personal markers. |
| `agent_layer` | The skill asks it only for `client`. For personal projects the answer is always yes. Yes renders `CLAUDE.md` and `.claude/` (reviewer agent, `/isolated-review` skill, rules, rubric and `settings.json`). No gives a repository without agent files. |
| `claude_commits` | If the agent layer is on, the skill asks this question. `never` (the default) and `ask` both add the constitution rule "Claude does not commit". `.claude/settings.json` then contains eight `deny` or eight `ask` entries, one for each usual way to make a commit: `Bash(git commit *)`, `Bash(git -C * commit *)`, `Bash(git -c * commit *)`, `Bash(git merge *)`, `Bash(git cherry-pick *)`, `Bash(git revert *)`, `Bash(git am *)` and `Bash(git rebase *)`. The scaffold adds nothing else. A personal `settings.local.json` cannot remove these prompts, because deny wins over ask, and ask wins over allow. `allowed` adds neither. |
| `personal_overlay` | If the audience is `client` and the agent layer is on, the skill asks this question (default no). Yes writes the git-ignored `/isolated-review-personal` skill. Personal projects always get it. This answer goes to the skill only, not to copier. |
| `decisions_dir` | The decisions folder. The default is `docs/decisions`. If you want a different folder, the skill asks for it. |
| Python pack questions | `python_version` and `observability`: [docs/packs/python.md](docs/packs/python.md#questions-the-pack-asks). |
| Project rules | Optional. For each rule, you give the rule, the reason and the enforcement. The skill writes them to `docs/scaffold/rules.project.md` in the guard format. |
| Run `make scaffold-ci` after rendering? | If you say yes, you approve in advance that the skill fixes and reruns until `make scaffold-ci` is green. |
| Destination directory | It must be missing or empty, and the parent directory must exist. |

After the render, the skill does these steps:

1. It writes only project-owned files (`docs/scaffold/rules.project.md` and `.claude/rubric.project.md`). It also offers the slim-path examples of the rendered `docs/scaffold/testing.md`, and writes the paths that you approve to `docs/scaffold/slim-paths.lines`.
2. It runs `make scaffold-hooks`.
3. If you said yes, it runs `make scaffold-ci`.
4. It gives you a suggested first commit message and tells you to commit now. An update needs a committed starting point. The skill never commits.

Start your next Claude Code session inside the new project (`cd <dir> && claude`). Claude Code loads project skills such as `/isolated-review` from the directory where the session starts and from its parents.

`scaffold.py new` has three options for testing and development. The skill adds them only on your request:

- `--dry-run` prints each step (git init, bootstrap, copier) and does not run it. The tag check still runs first.
- `--ref <tag-or-HEAD> --src <path>` renders a specific tag or an unreleased local checkout, for example a release candidate.
- `--allow-local-src` lets a client project render from a local `--src`. Without it, the script refuses, because copier records the local path in the client's `.copier-answers.scaffold.yml`. Use it for tests only.

### A first session in a new project

The normal loop for a small change:

1. Run `make scaffold-help` to see the targets.
2. Write a test and the code. Break the code on purpose, see the test turn red, and restore the code.
3. Write the red output as a block in `.review/evidence.md`, with the test ids as the test runner prints them.
4. Run `make scaffold-ci` until it is green.
5. Run `/isolated-review` and read the verdict.
6. If you made a decision with alternatives, add a record in the decisions folder.
7. Commit.

## `/scaffold:adopt` walkthrough

`/scaffold:adopt` adds the core to a repository that already exists. The steps follow `skills/adopt/SKILL.md`:

1. Preconditions. Start in the top folder of the repository. The repository needs at least one commit, and `git status --porcelain` must show nothing. The script refuses a repository that is already adopted (it has `.copier-answers.scaffold.yml`). It also refuses a v0.1.x scaffold project: use `/scaffold:update-project` for that.
2. Detect. `scaffold.py detect --dest .` finds these facts:
   - The decisions folder. It proposes the first of `docs/decisions`, `docs/adr`, `doc/adr`, `adr` and `docs/architecture/decisions` that holds a Markdown record. If there is none, it proposes `docs/decisions`.
   - The base branch, from `origin/HEAD`. If git does not know it, the skill asks.
   - The team's formatter hooks in `.pre-commit-config.yaml` (`formatter_hooks`), for example `black`, `prettier` or `end-of-file-fixer`, every hook id of the team (`precommit_hooks`), and the team's top-level `exclude` (`precommit_exclude`).
3. Questions. The skill asks `project_name`, `audience`, `agent_layer`, `claude_commits`, `personal_overlay`, `decisions_dir` and `base_branch`, in the same way as `/scaffold:new-project`. It also asks for optional rules, and whether to run `make scaffold-ci` afterwards.
   - If git tracks a `dbt_project.yml`, the skill proposes `packs: [dbt]`. It shows each dbt answer that `detect` found, with its source (for example `team uv.lock` or `scaffold pin`), and asks for the rest. The [dbt pack guide](docs/packs/dbt.md#adopt-with-the-dbt-pack) explains the questions and the refusals. Without dbt, `packs` is `[]`.
   - If `detect` found a formatter hook, the skill also asks `exclude_owned`: can adopt add one top-level `exclude` line to `.pre-commit-config.yaml` for the scaffold-owned files of this project? The default is yes. If the team has a hook that the script does not know, such as a `local` hook with the id `fmt`, the skill asks whether that hook rewrites files. A yes adds the line too.
   - The skill also asks for optional slim paths, for example `docs/`, and writes the approved ones to `docs/scaffold/slim-paths.lines` after copier.
4. Plan. `scaffold.py adopt --answers <file> --dest . --dry-run` renders into a temporary directory and prints the plan. The repository does not change. The plan lists:
   - the owned files that it adds, and the seeds that it creates or keeps
   - the blocks that it inserts, per file and part
   - the framework files: `.scaffold/guard.baseline` and the adoption record
   - with the dbt pack, the files of each dbt project: a missing `dbt-bouncer.yml` or `.sqlfluff`, and `.dbt-bouncer-baseline.json`
   - with `exclude_owned`, the outcome of the `exclude` edit that the real run will make: `added`, `combined` or `manual`. The script runs the edit in memory on the file that copier will leave, so the plan and the adoption record name the same outcome.

   The skill shows you the plan and waits for your approval.
5. The real run. After your approval, `scaffold.py adopt --answers <file> --dest .` creates the branch `scaffold-adopt-<YYYYMMDD-HHMM>` and runs copier on it. If an earlier run in the same minute kept that name, the run adds `-2`, `-3` and so on. Your own branch does not change.
6. The framework files. After copier, the script writes `.scaffold/guard.baseline` and the adoption record. Commit both.

   With `exclude_owned`, the script first adds the `exclude` line. The line keeps the team's hooks away from owned files, because a reformatted owned file creates a conflict at the next update. If the team already has a top-level `exclude`, the script combines the two patterns and keeps the team's pattern. If the script cannot edit the line safely, it changes nothing and prints the line or the merge to do by hand. The adoption record names the result: `added`, `combined`, `declined`, `manual` or `not needed`. The line covers only the scaffold-owned files of this project. For example, a core-only adopt does not cover `ruff.toml` or `pytest.ini`.

   The line also applies to the scaffold's own `gitleaks` commit hook. When that hook runs, it still scans the whole staged diff. But pre-commit skips it on a commit that changes only owned files, for example an update commit. `make scaffold-audit` still scans the full tree.

   Managed blocks need no exclude, because they are already in the form that prettier writes at default settings. Decision 0004 of this repository (`docs/decisions/0004-v0.2.2-formatter-coexistence.md`) gives the reasons.
7. The pre-check refusal. If a scaffold-owned path already exists, for example `scaffold.mk`, the script stops with exit code 2 before the branch and before any write. It lists the paths. Move or rename them, and run the skill again.
   - The script also refuses an existing `.scaffold/guard.baseline` and a `.scaffold/` folder that git ignores.
   - The pre-check also tries the block merge of each shared file, without a write. If a file cannot take its block, the script stops in the same way and names the file. Examples: invalid YAML, a `.pre-commit-config.yaml` without a block-style `repos:` line, a `.github/dependabot.yml` without `updates:`, or a broken `scaffold:` marker. With the agent layer on, another example is a `.claude/settings.json` that is not valid JSON or not an object with list-valued permissions.
8. Core only. Without a pack, the lint, typecheck and test gates are the deliberate omissions `scaffold-core-lint-na`, `scaffold-core-typecheck-na` and `scaffold-core-test-na`. Each one prints why it does not apply, and passes.
9. After the run, the skill runs `make scaffold-hooks`. If you said yes, it runs `make scaffold-ci` and fixes until green.
10. The skill never commits. It gives you a suggested commit message and tells you which shared files changed, only inside their `scaffold:` blocks.

Your own `make ci` and your CI workflow do not change. `scaffold-ci.yml` runs next to them. Your team decides in its branch protection whether `scaffold-ci` becomes a required check. A required check needs branch protection or a ruleset. A private repository has these only on a paid GitHub plan. When the script can read the visibility through `gh`, the adoption record says which case applies. `gh` is optional.

## `/scaffold:update-project` walkthrough

1. The working tree must be clean (`git status --porcelain` shows nothing). Copier refuses to update a dirty tree, so commit or stash first.
2. The skill asks whether to run `make scaffold-ci` afterwards. A yes approves the fix-and-rerun loop.
3. It runs `scaffold.py update --dest . --dry-run` and shows you what the update changes: the files, the versions in `pyproject.toml`, the permissions and the conflicts. It asks whether to run the update. On no, there is nothing to clean up.
4. It runs `scaffold.py update --dest .`. The script reads the template version of the project from `_commit` in `.copier-answers.scaffold.yml`. It compares that version with the plugin version (plugin version = template version). If the project is older, the script creates the branch `scaffold-update-<YYYYMMDD-HHMM>` and runs copier on it, with `--vcs-ref v<plugin version>`. If an earlier run in the same minute kept that name, the run adds `-2`, `-3` and so on. This is a 3-way merge, and it can leave conflict markers in files.

   If adopt wrote the scaffold's pre-commit `exclude` and the new version adds a scaffold-owned path, the update refreshes the scaffold part of that line after copier. Your own alternatives in the line stay. The script reads the owned paths from two preview renders, of your version and of the new one. The output line `pre-commit exclude:` names the outcome: `refreshed`, `unchanged` or `not refreshed`. If the file has no top-level `exclude`, the update skips this step and prints no `pre-commit exclude:` line. If you changed the line so that the script does not find the adopt-day pattern, the script makes no edit, and the outcome is `not refreshed`. The output line also names each owned path that your own `exclude` does not cover, even after `unchanged`. Add these paths by hand if your hooks rewrite those files.

   At its end, the script prints the same summary as the preview.

5. The script ends with one of these exit codes:
   - 0: the update is done. If the project is already at the plugin version and `--base-branch` gives no new name, it prints "nothing to update" and creates no branch. Update the plugin to get a newer template.
   - 1: the update left conflicts. The script lists each file and line. `make scaffold-guard` runs the same conflict scan and fails until you resolve every conflict.
   - 2: the script refused, and nothing changed. Most refusals come before the branch exists. Examples: the project is newer than the plugin, the answers file is missing, or `_commit` is unreadable. More examples: the tag of the plugin version cannot be reached, HEAD is detached, or the tree is dirty. Another one: no `base_branch` in the answers and no `origin/HEAD` (run again with `--base-branch <name>`). On a v0.1.x project, the script can also roll the branch back. If a git hook refuses the rename commit, or if `git mv` fails, it rolls back.
   - 3: copier, or a step after it, failed. You are on the update branch. To leave it, restore the tree (see below), then run `git switch -` and `git branch -D <branch>`.
6. After you resolve every conflict, the skill finishes:
   - If `.claude/skills/isolated-review-personal/` exists, it writes that folder again (`scaffold.py personal-skill --dest .`).
   - It runs `make scaffold-hooks`.
   - If you approved it, it runs `make scaffold-ci`.
   - It gives you a suggested commit message.

If `detect` finds dbt projects and the project has no dbt pack, the skill offers to add the pack. It then runs `scaffold.py update --dest . --add-pack dbt --answers <file>` in place of a normal update. See [the dbt pack guide](docs/packs/dbt.md#add-the-pack-to-an-adopted-repository).

`scaffold.py update` has three more options:

- `--dry-run` shows what the update changes, and does not change your project. It runs the update in a temporary clone and prints a summary.
  - It needs the network. It takes about 20 seconds, or up to a minute if adopt wrote the scaffold's pre-commit `exclude`.
  - It reads the last commit. It leaves out changes that are not committed and files that git ignores. If `.copier-answers.scaffold.yml` itself has such changes, it stops with exit code 2.
  - It does not run the git hooks of your team.
  - It also ends with exit code 0 if the update leaves conflicts. Exit code 2 means that the preview failed or that the script refuses the update.
  - `--add-pack` and `--answers` keep their own plan. They print no summary.
- `--ref <tag>` updates to a specific release, even at the plugin version.
- `--base-branch <name>` passes the base branch. If git does not know the default branch of the remote, use it for the first update. After your team renames that branch, run the update with the new name. The new name replaces the recorded answer.

How `--base-branch` works at each project version:

- At the plugin version, the script runs a normal update at the project's own template version, with the new answer. Only the answers file and the files that name the branch change: `scripts/scaffold/review-diff.sh`, `.github/workflows/scaffold-ci.yml`, `scaffold.mk` and `docs/scaffold/about.md`.
- On an older project, it is a normal update to the plugin version that also records the new name.
- If the name equals the recorded answer, the script exits 0. Its message then includes `The base branch is already <name>.`
- If the name is not a valid branch name, the script exits 2 before the update starts.

A typical conflict is a version pin. Suppose that Dependabot bumped `actions/checkout` in `.github/workflows/scaffold-ci.yml` of your project, and a new template release moved the same line to a different SHA:

```text
<<<<<<< before updating
      - uses: actions/checkout@<sha-A>  # v7.1.0
=======
      - uses: actions/checkout@<sha-B>  # v7.0.2
>>>>>>> after updating
```

Keep the newer version (here the Dependabot side, v7.1.0) and delete the markers. If a conflict is not about a version pin, the skill shows you both sides and asks.

To abandon an update:

1. Run `git reset; git checkout .`.
2. Run `git clean -d -n` to list the untracked files that the update created. Read the list.
3. Remove those files yourself with `git clean -d -f` (or `-i`).
4. Switch back with `git switch -`.
5. Delete the update branch with `git branch -D`.

`git merge --abort` does not apply, because copier does not leave a merge in progress.

### Updating a v0.1.x project

A v0.1.x project has the old layout. The update to v0.2.0 moves it to the one shape:

- On the update branch, the script renames `.copier-answers.yml` to `.copier-answers.scaffold.yml` and commits the rename. Copier refuses a dirty tree, and a staged rename counts as dirty. This is the only commit that the tooling makes. Your git hooks run on it. If a hook refuses it, the script rolls everything back and exits with code 2.
- Before copier compares the versions, a migration step moves each file that you edited to its new path. For example, `docs/constitution.md` goes to `docs/scaffold/constitution.md`, and `scripts/guard.py` goes to `scripts/scaffold/guard.py`. Copier replaces a file that you did not edit. `scaffold.py` finds the edited files by a hash that it records before copier runs. A manual copier update has no hashes, so the step moves every file.
- Copier has no earlier version of a moved file. So an edited file that moved shows conflict regions over the whole file. Keep your lines, and take the scaffold's new text for the rest.
- Copier deletes the files that the new version no longer renders, such as `Makefile` and `CLAUDE.md`, which are now managed files. The after-stage writes them back from `HEAD`. A file that you did not edit gets its new form. A file that you edited stays, and gets the scaffold blocks.
- The content of `project.mk` moves into the `Makefile`, and the script deletes `project.mk`.
- The script prints a list with the header "review these v0.1.x leftovers by hand; nothing was lost". The list names each legacy target or reference, for example the old `guard` target in your Makefile.

The output also has the line "sync_blocks: deferred to the v0.2.0 migration". This is expected.

### Updating a v0.2.0 project

The update to v0.2.1 adds two files. Commit both.

- If `.scaffold/guard.baseline` is missing, `make scaffold-guard-baseline` writes it.
- If the project has no adoption record, the update writes `<decisions_dir>/NNNN-scaffold-migration-record.md`. The record names the base branch and the open decision about a required check. If the v0.2.0 migration ran on this machine, the record also lists its leftovers.

If git does not know the base branch, the skill asks for it once (see `--base-branch` above). If you update without the plugin, pass `-d base_branch=<branch>` with the branch that pull requests merge into.

### Updating a v0.2.1 project

The update to v0.2.2 renames the block sources in `scripts/scaffold/blocks/`. Each source now ends in `.blocks`, for example `gitignore.blocks`. Copier deletes the old names, also a file that you edited.

The update adds no pre-commit `exclude` line. Only adopt adds that line. Without it, a team hook such as `black` or `prettier` reformats scaffold-owned files, and each reformat becomes a conflict at the next update. If your team's pre-commit hooks reformat files, add the line by hand after the update:

1. Find `agent_layer` in `.copier-answers.scaffold.yml`.
2. If `.pre-commit-config.yaml` has no top-level `exclude`, add one line above `repos:`. For `agent_layer: true`, add this line:

   ```yaml
   exclude: '^(?:\.copier-answers\.scaffold\.yml$|scaffold\.mk$|\.github/workflows/scaffold-ci\.yml$|\.claude/agents/scaffold-reviewer\.md$|\.claude/skills/isolated-review/|docs/scaffold/constitution\.md$|docs/scaffold/testing\.md$|docs/scaffold/about\.md$|scripts/scaffold/)'
   ```

   For `agent_layer: false`, add this line:

   ```yaml
   exclude: '^(?:\.copier-answers\.scaffold\.yml$|scaffold\.mk$|\.github/workflows/scaffold-ci\.yml$|docs/scaffold/constitution\.md$|docs/scaffold/testing\.md$|docs/scaffold/about\.md$|scripts/scaffold/)'
   ```

3. If the file already has a top-level `exclude`, keep your pattern. YAML keeps only the last `exclude` key, so a second line drops your pattern. Put both patterns in one line: `exclude: '(?:<your pattern>)|<scaffold pattern>'`. Write the scaffold pattern without its outer quotes.
4. Commit the line.

Adopt at v0.2.1 added no pack, so these lines cover only the owned files of a core-only project. Your hooks still see your own `ruff.toml` and `pytest.ini`.

### Updating a v0.4.x project with the dbt pack

The update to v0.5.0 adds four keys to `scripts/scaffold/dbt.yml`: `fabric_sql_host`, `fabric_query_timeout`, `decisions_dir` and `duckdb_version`. They render with defaults for every adapter.

- Run the scaffold update (`/scaffold:update-project`) before you run the gates. The new `dbt_gates.py` needs only `duckdb_version`. The other three keys belong to the warehouse script `dbt_warehouse.py` of the billed tier. A half-applied update stops with `run the scaffold update to render it`. Without `duckdb_version`, every dbt gate stops. Without one of the other keys, the targets of the billed tier stop. For example, a resolved conflict can drop a new line of `dbt.yml`.
- A BigQuery project with the billed tier needs no manual step after the update. Its egress record has no `**Adapter:**` line, and the scaffold reads such a record as BigQuery.
- A project on the `duckdb` adapter, on engine v1, now pins DuckDB 1.5.6 in its dbt env. This applies with or without the billed tier.

### Updating to v0.9.3

- No pin moves, so the update runs no migration. No check gets stricter. In your project, only the template version changes.
- The preview comes with the plugin. So it also works for an update from an older template version.
- `scaffold.py update --dry-run` no longer prints the copier command. A script that reads it from there has to change.
- Projects with the dbt pack: the summary names a dbt-bouncer or SQL formatter version that is older than the pin of the scaffold, with the command that changes it. A pin of your team is a good reason to keep the old one. A newer dbt-bouncer can report failures that `.dbt-bouncer-baseline.json` does not hold.

### Updating to v0.9.2

- No pin moves, so the update runs no migration.
- Projects with the dbt pack: the typecheck and test gates and the target `scaffold-dbt-bouncer-baseline` can turn red on a `ref` that is broken today. That happens when dbt's v2 parser is on, in the variable `DBT_ENGINE_USE_V2_PARSER`, in `dbt_project.yml` or in `~/.dbt/user_settings.yml`. The gates now turn that parser off for their own parse. Fix the `ref`.
- Projects with the dbt pack that set `warn_error`: the typecheck and test gates and the target `scaffold-dbt-bouncer-baseline` were always red since v0.8.0 on dbt-core, and now work.
- Projects with the dbt pack: `make scaffold-mutate` prints a `hint:` line when dbt finds no profile. The dbt section of `docs/scaffold/testing.md` says how to set one, and when a data test is the wrong test for a break.
- Text changes. `docs/scaffold/testing.md` and the managed `CLAUDE.md` block say that `### test:` names the tests that the one break turned red. They also say when a retired block needs a new one.

### Updating to v0.9.1

- No pin moves, so the update runs no migration. No check gets stricter.
- Every project: an evidence block can hold several `red:` lines, one per line of output. `broken:` stays unique. The guard accepts two mistakes that failed before: old red output above new output, and the output of a second break without its own `### test:` and `broken:` lines. Remove old lines by hand, and give each break its own block.
- Projects with the agent layer: the reviewer rates a wrong detail in the evidence as minor when the test was seen red. If a test was never seen red, the finding is important. A block with `superseded:` does not count as seen red.
- Text changes. `docs/scaffold/testing.md` and the managed `CLAUDE.md` block say how to copy several lines of red output.

### Updating to v0.9.0: the mutation helper

- No pin moves, so the update runs no migration. Existing projects keep the same pass and fail results. Nothing changes until a team runs `make scaffold-mutate`.
- Every project: two new make targets. `make scaffold-mutate SCAFFOLD_MUTATE=<name>` runs the breaks that `.review/mutations.md` names. For each break, it applies the break and runs the named tests. Then it puts the original text back, runs the tests again, and writes the evidence block in `.review/evidence.md`. It needs three things to write a block. Every named test went red with the break. Every named test passed after the restore. The guard accepts the block. `make scaffold-mutate-restore` puts back the original text after a run that stopped. `docs/scaffold/testing.md` gives the file format and the variables: `SCAFFOLD_MUTATE_FULL=1` (run every full test command), `SCAFFOLD_MUTATE_TIMEOUT` (seconds per command, default 1800) and `SCAFFOLD_MUTATE_DROP=1` (on the restore target: remove the lock and the backup only).
- Every project: the new owned script `scripts/scaffold/mutate.py` (standard library only) and the new owned file `scripts/scaffold/mutate-runner.lines`. The runner file holds one line per pack: the Python pack runs pytest ids, and the dbt pack runs dbt test names through `dbt_gates.py mutate-run`. A line has four fields separated by one TAB: the id pattern, the named command, the full command (or `-`) and the result regex.
- Every project: the update adds the seed `docs/scaffold/mutate-runner.lines`. It has comments only, so the pack lines apply until the team adds a line. A line there wins over the pack lines for the ids that its pattern matches. A line with the same id pattern as a pack line, character for character, replaces that pack line whole, its full command included.
- Every project: while `.review/mutate.lock` exists, the guard fails with `a mutation is still applied in <file> (make scaffold-mutate-restore)`. `make scaffold-mutate` writes the lock with each break and removes it when it restores the file. A lock stays only after a kill or a refused restore. CI has no `.review/` folder, so CI never sees it.
- dbt projects: the runner uses the team's own dbt profile and runs small queries in its target. `SCAFFOLD_MUTATE_DBT_TARGET` names the target. When it is empty, dbt uses the profile's default target, and some teams point that at production. The runner does not build the parents. A parent of the tested model can be missing in the target. Then the runner prints a `hint:` line with a command that builds the parents with no rows.
- Text changes. Constitution rule 2 says that a plan writes each break as a file, the old text, the new text and the tests. The omission "No mutation-testing tool" becomes "No tool that generates breaks". `docs/scaffold/testing.md` has three new bullets: the helper, the mutation file and what to do after a stop. The `CLAUDE.md` block asks to run `make scaffold-mutate`. The Python doctrine names the default runner, the narrow run and the parametrized ids. The dbt doctrine names the unit test runs, the target, the parents hint and the seed line. The add-a-pack checklist names a fifteenth fragment, `mutate-runner.lines`.

### Updating to v0.9.0: slim paths

- No pin moves, so the update runs no migration. Existing projects keep the same pass and fail results.
- Every project: the update adds the seed `docs/scaffold/slim-paths.lines`. Code in the paths that this file lists needs no mutation evidence. The gates and `/isolated-review` still apply. The file has comments only, so nothing changes until the team adds an entry. A missing file counts as empty, so every path then keeps the full rules.
- Every project: an entry is a pattern, whitespace, then `why: <reason>`, for example `docs/**  why: prose, no code`. The pattern is a git glob from the repository root. `*` stays inside one folder, and `**` crosses folders. The guard fails on a line without `why:`, or with an empty reason. It also fails on a pattern that git refuses, that starts with `:`, or that matches every file. An entry that matches no file yet gives a note, not an error.
- Every project: `make scaffold-guard` prints one new line, the tier of the changed files, for example `tier: 3 slim, 2 full, 4 test`. A test path wins over a slim path. Without a base branch, the line is `tier: not computed (<reason>)`. A change that adds entries for files that exist already gets `slim-paths.lines moves <n> existing files to slim` on the same line. The reviewer reports that as a finding, except in the change that adopts the scaffold.
- Every project: `/isolated-review` prints the same `tier:` line at the top of its input, before the diff. `scripts/scaffold/review-diff.sh` now runs `guard.py --tier` through uv. On a cold uv cache, uv can download a Python first, so the first review of a fresh clone is slower. If the call fails, the line is `tier: not computed (guard failed: <reason>)`, and the review goes on.
- Every project: the new owned file `scripts/scaffold/guard-test-paths.lines` lists the test paths of the packs. The Python pack adds `tests/**`. The dbt pack adds the `tests/**` folder of each dbt project, for its singular data tests. A dbt unit test sits in the model YAML, so it counts by the path of the model.
- Every project: a plan that adds a new kind of low-risk code proposes a slim entry with its reason. The human approves the entry with the plan. The reviewer checks that each new `why:` fits the code that the entry covers. The reviewer also judges every changed slim file against the `why:` of its entry.
- Managed block: the evidence checkbox in the `scaffold:core` block of `.github/PULL_REQUEST_TEMPLATE.md` names the slim paths. It now reads "Mutation evidence attached for every new or changed test of code outside the slim paths (what was broken, the red output)". The update writes it with the other managed blocks.
- Seed: in a new project, the first line of `.claude/rubric.project.md` ends with ", except for code in slim paths". An update never rewrites a seed. In an existing project, add these words to that line by hand.
- Text changes. Constitution rule 2 says that code in slim paths needs no mutation. `docs/scaffold/testing.md` has a new "Slim paths" bullet. The `CLAUDE.md` block and the reviewer agent name the slim paths. The Python and dbt doctrine lines give examples: Python code that computes nothing, and the `analyses/**` folder of each dbt project. The new-project and adopt skills ask for the first slim paths. The add-a-pack checklist names a fourteenth fragment, `guard-test-paths.lines`.

### Updating to v0.8.0

- No pin moves, so the update runs no migration. The release makes several gates check what their rule claims. Each line below names a check that can turn an updated project red, and its fix.
- Every project: a suppression whose `until:` starts with a past date fails the guard. The date is `YYYY-MM-DD`, or `YYYY-MM` read as the last day of the month. The error is `suppression expired: until: <date> is past (UTC)`. The guard compares with the UTC date, and the day itself is still valid. The guard checks every tracked file, so the failure shows on each pull request, also on one that does not touch the file. A guard baseline from before v0.8.0 holds no such line. Fix the debt, or set a new date.
- Every project: an `until:` value with the shape of a date that is no real date fails with `until: <value> is not a date (YYYY-MM-DD or YYYY-MM)`. Examples are `2026-02-30`, `2026-12-1` and `2026-13`. Write the date as `YYYY-MM-DD` or `YYYY-MM`. A value that does not start with such a date names an event, and the guard does not check it. Examples are `31-12-2026` (day first, not ISO), `2026-12-011` (not the shape of a date) and `the next release`.
- Every project: an evidence block with two `broken:` lines or two `superseded:` lines fails with `duplicate '<key>:'`. Write one block per mutation. The new key `superseded: <why>` retires a block that a fix round made stale. The guard then checks only its keys. From v0.8.0 to v0.9.0, a second `red:` line failed too. Since v0.9.1, it passes.
- Python projects: local guard runs (`make scaffold-guard`, `make scaffold-ci`) now check the test ids in `.review/evidence.md`. Each id must exist. The Python pack asks `pytest --collect-only`. Each block must also name at least one test from a file that the change touches. An id that no pack knows fails, for example a bare test name such as `test_rejects_negative` in a Python-only project. Copy each id as pytest prints it (`path::Class::test[case]`). With the dbt pack too, a bare name counts as a dbt id, and the guard accepts it unchecked. CI has no evidence file, because git ignores `.review/`. So CI prints `evidence: not checked (no .review/evidence.md)`.
- dbt projects without the Python pack: the guard accepts every evidence id unchecked, a pytest id (`path.py::test`) included. Only the key checks apply.
- Python projects: a `.review/evidence.md` left from an earlier change goes red on the next local run, because its ids no longer touch the diff. When you start a new change, delete or replace the file.
- Python projects: pytest can fail to collect the tests, for example on an import error in `conftest.py`, or on a `uv.lock` that `uv run --locked` refuses. Then the guard reports one `evidence ids: cannot check:` error. Fix the collection first.
- Python projects: the evidence checker clears `-m` and `-k` (`-m "" -k ""`). So a test that `addopts` or `PYTEST_ADDOPTS` deselect still counts as existing.
- Python projects: a `noqa` that suppresses nothing fails `make scaffold-python-lint` with `RUF100`. Remove the marker. For a logger call, bind the logger first, as the Python doctrine says (`log = get_logger(__name__)`, then `log.error(...)`). ruff does not see `get_logger(__name__).error(...)` as a logger call.
- Python projects: `RUF100` also flags a `noqa` code for a rule that the project does not select (`non-enabled: S101`). `ruff check --fix` removes the whole comment, its `why:` and `until:` text included. So fix these by hand.
- dbt projects: a test whose `ref()` names a missing model now fails the typecheck gate and the test gate. Before, dbt disabled such a test with a warning, and `dbt build` skipped it. Fix the `ref()`, or delete the test. The gates now parse in full every time (`--no-partial-parse`, and `DBT_PARTIAL_PARSE=false` for the parse), so a parse takes a little longer. The own parse of the billed-tier warehouse script does not change.
- dbt projects: a change without SQL now runs a smoke run over all `.sql` files of each project, and prints `no SQL changed; smoke run over <N> files`. The smoke run does not judge style. A file that sqlfluff cannot parse fails with `sqlfluff cannot parse SQL in files this change did not touch`. Fix the file, or list it in `.sqlfluffignore`. A sqlfluff crash fails too, for example on the `load_macros_from_path` line of a `.sqlfluff` without a `macros/` folder (see "Updating to v0.7.1"). For a sqlfmt team, a crash or a file that sqlfmt cannot parse (exit 2) fails, and format debt passes. The smoke run parses every SQL file on each change without SQL, in CI too. On a large repository this likely takes minutes (an inference, not measured).
- dbt projects: when a change has SQL, the gate checks only the changed files. So SQL that sqlfluff cannot parse fails every change without SQL, but a change with other SQL passes over the same file. A `.sqlfluffignore` entry needs the team's yes.
- dbt projects on engine v1: when `uv.lock` holds `dbt-core` and the adapter, the gates run the versions of the lock. They take dbt-core, the adapter, dbt-common, dbt-adapters, dbt-loom and, on the duckdb adapter, DuckDB. A Dependabot bump in `uv.lock` moves the gates too. The billed tier builds in the warehouse with the same dbt. So on BigQuery and Fabric, a Dependabot dbt bump also changes the dbt of the warehouse build. A lock that the gate tools cannot install fails with `the dbt versions in uv.lock do not install with the gate's tools`. Change the versions in `uv.lock`. The green line of the typecheck gate now ends with `(versions from uv.lock)` or `(versions from dbt.yml)`.
- dbt projects on engine v1: a malformed `uv.lock` fails every dbt gate, lint and audit included, because they all load the configuration. The `scaffold-dbt-lint` commit hook fails too. So does a lock that holds several versions of a package that the gates take from the lock, with no single entry for Python 3.12. dbt-core and the adapter decide whether the gates read the lock. The other packages count only in that case. Run `uv lock` again, or lock one version for Python 3.12.
- dbt projects with packages: the packages install again once after the update, and this needs network. The deps key now holds the adapter version, and the CI cache key starts with `dbt-2-` and hashes `uv.lock`. So each later change to `uv.lock` also misses the CI package cache once.
- Billed tier on the duckdb adapter: the make line of the warehouse script installs the DuckDB of the gates (`dbt_gates.py duckdb-version`). If the gates read the lock, that DuckDB comes from `uv.lock`. A run of `dbt_warehouse.py` outside make with another DuckDB stops with `the warehouse script runs DuckDB <x>, but the dbt gates run DuckDB <y>`. Run it through make.
- New dbt adopts and add-packs: the bouncer baseline step also parses with the new flags. So an existing test with a broken `ref()` fails adopt with exit 3 after the writes. Fix the ref, then run the target `scaffold-dbt-bouncer-baseline` again. A lock that clashes with dbt-loom also fails there (exit 3), not at a later gate.
- New dbt adopts: SQL that sqlfluff cannot parse now fails adopt step 9 (`make scaffold-ci`) and every later change without SQL. A change with SQL passes over the same file. A `.sqlfluffignore` entry needs the team's yes.
- The change mode of `scaffold.py update --answers` now takes `dbt_version`. The update checks that the new version installs. When `uv.lock` is the source, `dbt.yml` is only the fallback. See [Which dbt the gates run](docs/packs/dbt.md#which-dbt-the-gates-run).
- Text changes. The constitution states the date rule of `until:`. `docs/scaffold/testing.md` and the `CLAUDE.md` block state the evidence rules: ids as the test runner prints them, at least one test from a changed file, `superseded:`, and the CI line. The Python doctrine names the pytest id form and a known gap. If another id in the evidence file is valid, a `.py` file that holds no tests passes. The add-a-pack checklist names a thirteenth fragment, `guard-evidence.lines`.

### Updating to v0.7.3

- No pin moves, so the update runs no migration. No manual step is needed.
- Python projects: `configure_logging` gets the keyword `log_uncaught`. Set it to `True` to turn on the hook. It is off by default, so nothing changes until your entry point passes it. With it, an uncaught exception logs only its type and the place of the raise (module, line and function). This applies in the main thread and in other threads. The log holds no exception text and no file path. On Ctrl-C, the hook prints only `KeyboardInterrupt`, and the exit code stays 130. The hook does not cover a child process, `sys.unraisablehook` (an exception in `__del__`) or an exception in an asyncio task. The testing doctrine in `docs/scaffold/testing.md` and the rule `.claude/rules/scaffold-python.md` now name the hook.
- Python projects: the tests of the hook are in the seed `tests/test_logging_setup.py`. An update never rewrites a seed, so an existing project gets the function but not the tests. To get the tests, copy them from a new render. Also copy the two `excepthook` lines in the `isolated_logging` fixture and the new imports at the top of the file. The hook tests replace `sys.excepthook` and `threading.excepthook`. Without the two fixture lines, the hook stays in place for the tests that run later.
- Python projects: the owned `ruff.toml` gets a reason comment above each `per-file-ignores` entry. One new entry exempts `src/*/_scaffold/logging_setup.py` from `BLE001`, because the hook catches every exception on purpose: it must never raise. The lint result of your own code does not change.
- New projects and new adopts: the adoption record says whether the repository can have a required status check. A required check needs branch protection or a ruleset, and a private repository on GitHub Free has neither. The script reads the visibility of the repository (public, private or internal) through `gh`. It then writes the sentence for that case. The script asks `gh` about the `origin` remote only. A new project has no remote when the script runs, so its record always gets a general sentence. Only an adopt of a repository with a GitHub `origin` on github.com can get a specific sentence. If there is no `origin`, `origin` is on another host, `gh` is missing or not logged in, or the read fails, the record gets the general sentence. `gh` stays optional. A dry run reads nothing. Existing records do not change.
- The corrected ty note under "Updating to v0.7.2" ships with this release. The fix reached `main` after v0.7.2. ty 0.0.108 split `unresolved-import` into `import-not-found` and `missing-module-member`. The first note named only `import-not-found`. If you renamed every ignore comment to `import-not-found`, check each one against the error that `ty check` reports on that line.
- Text changes. The Python guide says that `ScaffoldSettings` reads `.env` from the working folder. The dbt guide says that a dbt project with no `.sql` file fails the lint and test gates. The dbt guide and the update skill tell you to check the add-pack record before you accept it. A project can enforce a scaffold rule with its own gate. For that case, the update skill tells you to state the rule in `docs/scaffold/rules.project.md`. The adopt skill and this README say which repositories can have a required check. The notes for v0.7.1 and v0.7.2 below have new sentences: the reason for the naming rule, and that dbt-jobs-as-code 1.23.0 moves in every dbt project.

### Updating to v0.7.2

- Python projects: the update bumps ruff to 0.17.6 and ty to 0.0.108 in `uv.lock`. A tool that the lock already has at a higher version stays as it is. ty 0.0.108 warns on a `@contextmanager` function with the return type `-> Iterator[...]`. Change the return type to `-> Generator[...]`. The typecheck gate treats a warning as a failure. ruff 0.17.6 needs no change. A probe on a real project with long pragma lines found no new finding and no reformat.
- Python projects: ty 0.0.108 split the rule `unresolved-import` in two. A module that ty cannot find is now `import-not-found`. A name that an existing module does not have, as in `from os import no_such_name`, is now `missing-module-member`. A `# ty: ignore[unresolved-import]` comment, or an `unresolved-import` entry in the project's ty configuration, now gets a warning, and the typecheck gate fails. For each comment, use the rule in the error that `ty check` reports on that line. In the configuration, name both rules. ty's own warning suggests `import-not-found` in every case. For a name that an existing module lacks, that is wrong. The comment then suppresses nothing, and ty reports it as an unused ignore, so the gate fails again.
- Existing projects keep their stored dbt tool versions. New adopts and add-packs get dbt-core 1.12.7, dbt-oss 2.0.11, dbt-bouncer 4.8.0, sqlfluff 4.5.0 and sqlfmt 0.32.0.
- These pins move on update for existing projects: pre-commit 4.7.0 and setup-uv v10.4.0 in the scaffold workflows (every project), dbt-jobs-as-code 1.23.0 (every dbt project), and azure-identity 1.27.0 and mssql-python 1.18.0 (Fabric billed tier). Only dbt platform orchestration uses dbt-jobs-as-code. A self-hosted project gets the pin too, and the pin does nothing there.
- Databricks: a resolver check installed dbt-core 1.12.7 with dbt-databricks 1.13.1. dbt-databricks 1.12.6 refuses dbt-core 1.12.7, because it accepts only dbt-core versions below 1.12.6. The adopt pin check refuses that pair.
- DuckDB stays at 1.5.6. DuckDB 2.0.1 writes storage version 999, and dbt-oss 2.0.11 reads only versions 64 to 68.

### Updating to v0.7.1

- Python projects: if the scrub-keys file is missing, the new function `require_scrub_keys(path)` raises an error. Change the call at the entry point to `configure_logging(Settings(), require_scrub_keys(REPO_ROOT / "scrub_keys.txt"))`. [docs/packs/python.md](docs/packs/python.md) shows how to find `REPO_ROOT`. The old `load_scrub_keys` still works, and it still returns an empty set for a missing file. Existing projects do not get the new seed tests, because the update never rewrites a seed.
- Python projects: JSON logs and console logs now both carry the traceback as plain text, with no local variables. That text includes the exception message, which the scrubber does not mask, and it goes wherever stderr goes. Privacy-bound code logs the exception type only. The Python doctrine shows the pattern with `noqa: TRY400`. Developers no longer see the rich console tracebacks.
- The scaffold hooks now run at the pre-commit stage only. The `gitleaks-tree` hook stays manual. `make scaffold-hooks` now also installs every hook type that `.pre-commit-config.yaml` uses, and it fails on an invalid config. After this update, run `make scaffold-hooks` again in every clone. A clone that installed only pre-push hooks runs no scaffold hooks until then. A team hook without a stage now also runs at each installed hook type, for example on push.
- `stages: [pre-commit]` needs pre-commit 3.2 or newer in every tool that reads `.pre-commit-config.yaml`. The scaffold's pinned pre-commit (4.6.2 or later) is new enough. A team's own older pre-commit is not.
- With `claude_commits: never` or `ask`, `.claude/settings.json` now denies or asks eight ways to make a commit: `git commit`, `git -C <dir> commit`, `git -c <key>=<value> commit`, `git merge`, `git cherry-pick`, `git revert`, `git am` and `git rebase`. The sync of `.claude/settings.json` removes the entries that the previous scaffold render wrote, and the two `git commit` entries of older scaffold versions. It prints a warning for each entry that it removes. If you switch modes (to `allowed`, or between `never` and `ask`), the sync also removes a team entry that is identical to a scaffold entry. Add it again after the update.
- dbt projects: if the `macros` folder does not exist, the seed `.sqlfluff` does not name it. The dbt lint gate now reports a sqlfluff crash as a crash, not as lint findings. The update does not rewrite an existing `.sqlfluff`. If your project has no `macros/` folder, delete the `[sqlfluff:templater:jinja]` section with `load_macros_from_path` from `.sqlfluff`. Or create `macros/` and commit a file in it.
- The copier commands in the guard message and in `scripts/scaffold/dbt.yml` now keep the template version (`--vcs-ref=:current:`). Before, they pulled the newest template.
- Text changes. The guard's `review-only rules:` count rises by 1, or by 2 with the dbt pack. The constitution rules on naming, suppressions and logging scope have new words. The evidence format in `CLAUDE.md` is now one block per mutation. The ruff input count now includes `.md` and `.ipynb` files. The no-packages line of the dbt audit now ends with "this gate checked nothing". The constitution now says that only review checks naming. A project with `check_model_names` in its `dbt-bouncer.yml` also checks naming with a gate, so it states the rule in `docs/scaffold/rules.project.md` with `Enforced by: gate(make scaffold-dbt-test)`.

### Updating to v0.7.0

- No manual step is needed. The template renders the same files as v0.6.0, so the update changes only `_commit` in `.copier-answers.scaffold.yml`.
- If `.pre-commit-config.yaml` has no top-level `exclude`, the update now skips the `exclude` step. It renders no previews and prints no `pre-commit exclude:` line. Before, it printed a hint with the owned paths that the new release added. A team without the line needs every owned path, so the hint was not a full fix. The steps in "Updating a v0.2.1 project" show how to add the line by hand.
- The other changes are in this repository's own CI and releases. Dependabot now also bumps the hook revs in this repository's `.pre-commit-config.yaml`. A release run from a branch other than `main` now fails in its first step, with a message. Before, the release job was skipped, and the run showed green. New tests run the guard inside a rendered BigQuery and Fabric billed project, and run the steps of "Updating to v0.6.0" end to end.

### Updating to v0.6.0

An update alone keeps two old behaviours for a project adopted before v0.6.0. Both new answers default to true, so the update does not detect again.

- A sqlfluff team still gets the scaffold's `scaffold-dbt-lint` commit hook next to its own sqlfluff hook, so each commit lints its SQL twice. To stop this, write `{"dbt_lint_hook": false}` to a file outside the repository. Run `scaffold.py update --dest . --answers <file> --dry-run`, then the same command without `--dry-run`. `/scaffold:update-project` does this for you. The run rewrites the `scaffold:dbt` block of `.pre-commit-config.yaml` without the hook. The dbt lint gate `scaffold-dbt-lint` stays.
- A team that keeps its own pull request template in another place still has the scaffold's `.github/PULL_REQUEST_TEMPLATE.md`. GitHub shows one template only, so the team's template can stop showing. The change mode does not take this core answer. After the update to v0.6.0, run copier yourself on a clean tree:

  ```bash
  uvx copier@9.19.1 update -a .copier-answers.scaffold.yml --trust --defaults --vcs-ref v0.6.0 -d pr_template_block=false
  ```

  Copier then removes the block source `scripts/scaffold/blocks/PULL_REQUEST_TEMPLATE.md.blocks`. The sync then leaves `.github/PULL_REQUEST_TEMPLATE.md` as it is. If the scaffold created that file, delete it by hand. If the team wrote its own text into it, delete only the `scaffold:core` markers and the lines between them. This run has no preview and no rollback.

Three changes reach the pre-commit `exclude` line. No manual step is needed.

- A plain update now refreshes the scaffold part of the adopt-day `exclude` line when the new version adds an owned path, as add-pack does. Your own alternatives in the line stay. If the file has no top-level `exclude`, or you changed the line so that the script does not find the adopt-day pattern, the update makes no edit. It never forces a line. The output line `pre-commit exclude:` names the outcome and each owned path that your `exclude` does not cover.
- The dry run of adopt and of update shows the real outcome of the `exclude` edit, for example `combined` or `manual`, not only "approved".
- Adopt also adds the line for a formatter hook that the scaffold does not know, such as a `local` hook with the id `fmt`, if you approve it. `detect` prints every hook id of the team as `precommit_hooks`.

### Updating to v0.5.3

- The secret scan now skips the untracked files in the folders that tools generate. The core skips `.venv/`, `node_modules/` and `__pycache__/` at any depth. The dbt pack also skips `dbt_packages/`, `dbt_internal_packages/`, `target/` and `logs/` at the root of each dbt project, and `.scaffold/dbt/` at the root of the repository. A file that git tracks is always scanned. Before, a test file of a dbt package in `dbt_packages/` gave a false positive after `dbt deps`, and `scaffold-ci` was red. The scan still covers every other file, including files that git ignores, such as `.env`. You get the change with the scaffold update (`/scaffold:update-project`). The update adds `scripts/scaffold/secret-scan.sh` and `scripts/scaffold/secret-scan-skip.lines`, and changes the `gitleaks-tree` hook in the scaffold block of `.pre-commit-config.yaml`. No manual step is needed. Your `.gitleaks.toml` and `.gitleaksignore` still apply.

### Updating to v0.5.2

- The scaffold update now runs copier 9.19.1, not 9.18.2. No manual step is needed. The scaffold's tests run the same copier version, and a test keeps the two pins equal.

### Updating a v0.5.0 project with the billed tier

- Each egress record must start with its number, for example `0007-scaffold-warehouse-egress.md`. From v0.5.1, a record without a number prefix stops the billed build and the guard `scaffold-dbt-guard`. This applies on BigQuery and on Fabric. The guard is one of the free gates of `scaffold-ci`, so the free gates stop too. The message is `the egress record <path> has no record number: name it NNNN-scaffold-warehouse-egress.md`. The scaffold always writes the number, so only a record that the team renamed by hand stops. Give it its number back.
- The newest egress record is now the one with the highest number, as for the risk record. The two differ only from record 10000 on.
- On Fabric, apply the lakehouse DENY on the SQL endpoint of each lakehouse in the workspace. See [The CI identity on Fabric](docs/packs/dbt.md#the-ci-identity-on-fabric). Records that v0.5.0 wrote do not name it, because the scaffold writes a record once.

## Ownership and extension points

Each path that the scaffold writes is in exactly one class. The only exceptions are the six decision records named under Framework. The class decides who writes the file and what an update does to it. `template/ownership.yml` is the source of this table. The render tests make sure that every rendered file is in exactly one class.

| Class | Written by | On an update | Files |
|---|---|---|---|
| Owned | copier | Merged with the new template version (3-way). Change these files only through a template update. Dependabot can bump version pins in them. | `.copier-answers.scaffold.yml`, `scaffold.mk`, `.github/workflows/scaffold-ci.yml`, `.github/workflows/scaffold-dbt-deps.yml` (only with the dbt pack), `.github/workflows/scaffold-dbt-warehouse.yml`, `.github/workflows/scaffold-dbt-sweep.yml` (both only with the billed tier of the dbt pack), `.github/workflows/scaffold-dbt-jobs.yml` (only with dbt platform orchestration), `.claude/agents/scaffold-reviewer.md`, `.claude/skills/isolated-review/**`, `.claude/rules/scaffold-*.md`, `docs/scaffold/constitution.md`, `docs/scaffold/testing.md`, `docs/scaffold/about.md`, `scripts/scaffold/**`, `ruff.toml`, `ty.toml`, `pytest.ini`, `src/*/_scaffold/**`, `tests/canary/**` |
| Managed | `scripts/scaffold/sync_blocks.py` | Only the `scaffold:<part>` blocks are written again. Everything outside the blocks is yours. `.claude/settings.json` has no comments, so it gets only the entries in `scripts/scaffold/settings.lines`. | `Makefile`, `.gitignore`, `.pre-commit-config.yaml`, `.github/dependabot.yml`, `.github/PULL_REQUEST_TEMPLATE.md`, `CLAUDE.md`, `.claude/settings.json` |
| Seed | copier, once, for a missing file | Not overwritten. One exception: for a decisions folder other than `docs/decisions`, the template renders `_template.md` into that folder, and the logfire ADR for a client project. On an update, these files can end in a reported conflict. A copy that you deleted is not recreated. Records that you wrote yourself are never touched. | `docs/scaffold/rules.project.md`, `docs/scaffold/slim-paths.lines`, `docs/scaffold/mutate-runner.lines`, `.claude/rubric.project.md`, the decisions folder (`<decisions_dir>/**`), `docs/handovers/**`, `README.md`, `scrub_keys.txt`, `src/*/settings.py`, `tests/conftest.py`, `tests/test_logging_setup.py` |
| Framework | `scaffold.py` (adopt, `update --add-pack`, `update --answers`, the pack bootstrap) or the v0.2.1 migration | Created once, never rendered. A pack migration can bump the pinned dev tools in `pyproject.toml` and `uv.lock` (`bump_tools.py` for ty and ruff), and it never lowers a version. | `.scaffold/guard.baseline`, `<decisions_dir>/NNNN-adopt-project-scaffold.md`, `<decisions_dir>/NNNN-scaffold-migration-record.md`, `<decisions_dir>/NNNN-scaffold-add-pack-<pack>.md`, `<decisions_dir>/NNNN-scaffold-warehouse-egress.md` (written only with the billed tier of the dbt pack), `<decisions_dir>/NNNN-scaffold-fabric-ci-risk.md` (written only with the billed tier on Fabric), `<decisions_dir>/NNNN-scaffold-platform-egress.md` (written only with dbt platform orchestration) (these six records sit in the seed folder of the decisions, the only paths in two classes), `pyproject.toml`, `uv.lock`, `.python-version`, `src/*/__init__.py`, and for the dbt pack `dbt-bouncer.yml`, `.sqlfluff` and `.dbt-bouncer-baseline.json` in each dbt project (a team file at these paths stays the team's) |
| Local | the plugin (`scaffold.py personal-skill`) | Written again by `/scaffold:update-project`. Git ignores it. | `.claude/skills/isolated-review-personal/**` |

The managed blocks use the comment style of each file. The markers are `>>> scaffold:<part> >>>` and `<<< scaffold:<part> <<<`, and `<part>` is `core` or a pack name. `scripts/scaffold/sync_blocks.py` writes the blocks on every render and update. Put your own lines outside the blocks.

To change the behavior of the scaffold, use an extension point:

| To change | Use |
|---|---|
| Make targets | Your own `Makefile`, above the scaffold block. |
| Rules and deliberate omissions | `docs/scaffold/rules.project.md` |
| Review rubric | `.claude/rubric.project.md` |
| Which code needs mutation evidence | `docs/scaffold/slim-paths.lines` |
| How tests run for `make scaffold-mutate` | `docs/scaffold/mutate-runner.lines` |
| Python settings | `src/<pkg>/settings.py`. See [docs/packs/python.md](docs/packs/python.md). |

## Add-a-pack checklist

1. Create `template/packs/<name>/` with the files that the contract test requires:
   - `pack.yml` and `questions.yml`
   - the fifteen fragments that the core files include for each selected pack: `make.mk.jinja`, `precommit.yml.jinja`, `ci-setup.yml.jinja`, `constitution-rules.md.jinja`, `constitution-omissions.md.jinja`, `doctrine.md.jinja`, `dependabot.yml.jinja` (ecosystem entries only, because `github-actions` and `pre-commit` belong to the core block), `gitignore.lines`, `guard-evidence.lines` (the pack's test id lines), `guard-exempt.lines`, `guard-suppressions.lines`, `guard-test-paths.lines` (the pack's test paths), `mutate-runner.lines` (the pack's runner line), `secret-scan-skip.lines` (the generated folders that the secret scan skips) and `rubric.md`

   By convention, an included fragment ends without a trailing newline.
2. Name the pack's make targets `scaffold-<name>-<gate>`. Add each gate to its `SCAFFOLD_*_TARGETS` list in `make.mk.jinja`, for example `SCAFFOLD_LINT_TARGETS += scaffold-<name>-lint`. The first recipe line of each real gate is `@uv run --script scripts/scaffold/inputs.py <label> <pathspec>...`. If the pack cannot fill a gate, put the gate under `gates_na` in `pack.yml`, as `<gate>: {reason, trigger}`. Never write a `-na` target by hand.
3. The pack's gitignore, pre-commit and Dependabot fragments become `scaffold:<name>` blocks in the managed files. Do not put a `rev:` that Dependabot bumps in the pre-commit fragment. Every update rewrites the block and undoes the bump. Use a `repo: local` hook, or add the repository to the Dependabot ignore list.
4. In `pack.yml`, set these keys:
   - `name`
   - `mode` (`in_place` or `subdir`), `bootstrap` (the commands) and `marker` (the file whose presence skips the bootstrap). `scaffold.py` uses these three.
   - `framework_owned`: the framework paths that `scaffold.py` writes for the pack. The contract tests read it.
   - `requires`: documentation only.

   A pack for existing repositories also needs its adopt steps in `scaffold.py` and an entry in `ADDABLE_PACKS`, as the dbt pack has.
5. In `questions.yml`, gate every question with `when: "{{ '<name>' in packs }}"`. Add the seed paths of the pack to `_skip_if_exists`. Do not put `_tasks` in this file. Copier keeps only the `_tasks` of the last document and silently drops the core tasks.
6. Add `<name>` to the `packs` choices in `copier.yml`.
7. Name each file that belongs only to the pack with a condition: `{% if '<name>' in packs %}file{% endif %}`.
8. In `template/ownership.yml`, put every path of the pack in one of the five classes. The union of `_skip_if_exists` must equal the seed class, or the contract test fails.
9. If a release stops rendering a path, add an entry for it to `template/migrations.yml`. The migrations test fails on a path that the previous release rendered and that has no entry. If only the old render had a folder, copier deletes the whole folder, team files included. So a folder that the template stops rendering needs a `restore` entry for the team's files under it, or it must stay rendered.
10. Add matrix rows in `tests/test_render_matrix.py` and update `test_matrix_size`.
11. Write `docs/packs/<name>.md` (guide and FAQ). The contract test requires it.
12. Run `make ci` and `make e2e`.

## Release procedure

1. Set the same `version` in `.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json`, as plain `X.Y.Z`. The tests make sure that the two files agree. Merge to `main`.
2. Immediately after merging, run the `release` workflow from `main` with the version as input, without the `v` prefix: `gh workflow run release.yml --ref main -f version=0.2.0`. The marketplace serves `main`, so a plugin installed before the tag exists has no template to render. `scaffold.py` then refuses with "has no template release yet".
3. The workflow fails in its first step if it runs from a branch other than `main`. Then it runs `make ci`, which makes sure that both manifests match the input. Then it runs `make test-serial` and `make e2e`. Then it creates the tag `v<version>` and the GitHub release.

Do not create a tag by hand. `/scaffold:new-project` renders the tag, so the tag must exist only on a commit that passed the release run.

The CI runner image is pinned to `ubuntu-24.04`, in this repository and, for generated projects, through `runner_image` in `template/pins.yml`. Dependabot does not update `runs-on` labels, so bump the runner by hand.

The repository has its own make targets:

- `make lint` runs ruff on the repository and a line-length check (120) on the template scripts. It also reads the scripts as Python 3.11, the oldest version that they declare, and runs a format check on the scripts, the tests and the template scripts.
- `make test` runs the unit, contract and render tests, plus actionlint, zizmor and a pre-commit configuration check. It runs them in parallel (pytest-xdist). `make test-serial` runs the same tests in one process.
- `make audit` runs a secret scan of this repository.
- `make matrix` runs the render matrix. `make ci` runs it with lint, test and audit.
- `make e2e` renders two real projects (personal on Python 3.14, and client without the agent layer) and runs their `make scaffold-ci`. It needs network access. It also tests these items:
  - the canary mutations
  - a planted secret, which must turn the audit red, also in a git-ignored `.env`, in a `logs/` folder that dbt did not write, and in a tracked file under a skipped folder. The same secret in an untracked generated folder (`.venv/`, and `dbt_packages/` with the dbt pack) must not turn it red.
  - the `.gitignore` block and `make scaffold-hooks`
  - a real update from v0.1.0
  - the update from v0.1.3 to v0.2.0, of a project that you did not edit and of an edited one
  - an adopt into a repository shaped like the spike fixture
  - the README steps that stop the scaffold's pull request template in a project adopted at v0.5.3 and updated to v0.6.0
  - the replay guard: an update skips the template tasks in copier's replay copies
  - an adopt with the dbt pack, and the refusal of dbt pins that do not install together
  - the dbt pack added to a core adopt with `update --add-pack dbt`
  - each dbt gate on a real dbt fixture (`tests/e2e/test_dbt_gates_e2e.py`): a clean run passes, and a planted defect fails
  - the mutation helper (`tests/e2e/test_mutate_e2e.py`) in a rendered Python project, and in an adopted dbt fixture on dbt v1 and dbt v2-oss. `make scaffold-mutate` turns the named tests red, restores the file and writes a block that the guard accepts. On the dbt fixture, the parents of the tested model are missing at first. So the first run writes no block and prints the parents hint. The test runs the hint's command, and the second run writes the block.

## Troubleshooting

Each entry gives the symptom, then the cause and the fix.

- Copier asks for trust or refuses to run tasks. The template runs `_tasks` (the block sync and `uv add`) and migrations, and copier runs them only with `--trust`. `scaffold.py` passes it. If you run copier by hand, add it yourself.
- A pack question is missing from `.copier-answers.scaffold.yml`. This is a silent `!include` miss. `copier.yml` includes `template/packs/*/questions.yml`, and a wrong path or glob includes nothing without an error. The render tests name it: "pack question ... missing (silent !include miss?)".
- `/isolated-review` does nothing. The `allowed-tools` of the skill must cover every `` !`cmd` `` that it runs. Without `allowed-tools: Bash(./scripts/scaffold/review-diff.sh)`, the diff never reaches the reviewer. The contract test covers this.
- `/isolated-review` reports `BASE UNRESOLVED: <base_branch>`. Neither `origin/<base_branch>` nor the local branch exists, so the script cannot find the merge base. The reviewer stops with `DO NOT SHIP`. If the branch exists on the remote, run `git fetch origin <base_branch>`. If your team renamed the branch, run `scaffold.py update --dest . --base-branch <new name>`, or run `/scaffold:update-project` and give the new name. This works at any template version (see `--base-branch` in the update walkthrough).
- `make scaffold-guard` fails with "conflict marker left by a template update". An update left a conflict in that file and line. Resolve it, and run the guard again.
- An update gives conflicts. This is expected on owned files that you edited. Take the template side and apply your change again through its extension point. A v0.1.x file that moved to a new path shows conflict regions over the whole file. For that case, follow "Updating a v0.1.x project".
- An update always conflicts on a SHA pin. Dependabot and the template both bump the action SHAs in `scaffold-ci.yml`. The gitleaks hook is not affected, because Dependabot ignores it. If both moved a line to different SHAs, take the newer.
- `.gitignore`, the `Makefile` or another shared file changed. These are managed files. On every render and update, `scripts/scaffold/sync_blocks.py` writes the text between the `>>> scaffold:<part>` markers again. Put your own lines outside the blocks.
- A project rendered from a dirty template tree cannot be updated. Its `_commit` names a state that is in no commit, so copier has no base to compare with. Render only from a release tag or a clean commit.
- `scaffold.py new` exits with code 2 and "client projects must be rendered from the published template". A client render from a local `--src` records your local path in `.copier-answers.scaffold.yml`. Render client projects from `gh:arhx91/project-scaffold`.
- `scaffold.py` says "native Windows is not supported in this release". Run the scaffold inside WSL.
- Adopt is refused: "these scaffold-owned paths already exist". The repository already has a file at a path that the scaffold owns, for example `scaffold.mk`. Nothing was written. Move or rename the file, and run `/scaffold:adopt` again.
- Adopt is refused: "adopt refused before any change — sync_blocks: …". A shared file cannot take its scaffold block, for example because its YAML is not valid. Nothing was written. Fix the file that the message names, and run `/scaffold:adopt` again.
- Adopt is refused because of the python pack. The python pack is for new projects only in this release. Adopt with no packs (core only).
- Adopt or add-pack is refused: "dbt-bouncer <version> has no baseline support". The dbt pack needs dbt-bouncer 4.0.0 or later, because older releases have no baseline. Nothing was written. Upgrade the team's dbt-bouncer pin, commit it, and run the command again.
- Adopt or add-pack is refused: "dbt_projects lists <folder>, but <folder>/dbt_project.yml does not exist". Each `dbt_projects` entry must be a folder with a `dbt_project.yml`. Nothing was written. Correct the answer, and run the command again.
- Adopt or add-pack is refused: "the dbt pins do not install". The resolver output names the versions that do not install together, for example an adapter that caps dbt-core. Nothing was written. Pick versions that install together, and run the command again. This check needs network.
- Adopt or add-pack exits with code 3, and the record says "Bouncer baselines: not taken". The bouncer baseline step failed, for example without network. Fix the cause. In a repository with several dbt projects, first delete each `.dbt-bouncer-baseline.json` that the failed run wrote. Then run the `scaffold-dbt-bouncer-baseline` target with make on the same branch. Commit each `.dbt-bouncer-baseline.json`.
- A dbt gate fails on its first run without network. The first run downloads the pinned tools and runs `dbt deps`. Later runs use the cache.
- dbt pack questions (sqlfmt or sqlfluff, the team's pins, package macros, other CI systems, what the free gates do not prove): see the FAQ in [docs/packs/dbt.md](docs/packs/dbt.md#faq).
- An update of a v0.1.x project made a commit. This is the rename commit of the answers file, the only commit that the tooling makes. See "Updating a v0.1.x project".
- After a v0.1.x update, the legacy `guard` target fails. Your old Makefile kept its v0.1.x targets, and they call paths that moved. Remove or change each target in the list under "review these v0.1.x leftovers by hand; nothing was lost". The scaffold's target is now `scaffold-guard`.
- `/scaffold:update-project` says "update the plugin first". The project was rendered or updated from a newer template than the installed plugin. Run `/plugin marketplace update arhx91-scaffold`, then `/plugin update scaffold@arhx91-scaffold`, and try again.
- The error "plugin vX has no template release yet" shows. The plugin was installed from `main` before the release workflow created the tag. Run the release workflow, or install the released plugin again.
- The error "could not check ... (git ls-remote exit N)" shows. The script did not reach the remote. Make sure that you have network access and HTTPS git credentials.
- You want to apply the same template version again. `--ref` does not apply a version that the project already has, because copier keeps it. Use `copier recopy`, or abandon the update as described above and start a new one.
- A `gh:` render cannot clone the private repository. `gh:arhx91/project-scaffold` resolves to `https://github.com/...`, so git needs HTTPS credentials (for example through `gh auth setup-git`).
- `make scaffold-audit` is red on your machine but green in CI. The secret scan covers the working tree, including files that git ignores, such as `.env`. A real token in a local `.env` turns it red. This is intended. The scan skips only the untracked files in the folders that tools generate, such as `.venv/` and `dbt_packages/` (`scripts/scaffold/secret-scan-skip.lines`).
- `make scaffold-audit` stops with `secret-scan: find could not list the working tree` or `could not copy the files`. A folder or a file in the working tree cannot be read, for example a Docker volume owned by root, such as a Postgres data folder. The scan fails, so that it never passes without a file. Move the volume out of the repository, or make it readable.
- The first `make scaffold-audit` is slow or fails offline. On the first run, pre-commit downloads the hook repositories and installs Go, which needs network access.
- Python pack questions (the canary after a ty bump, Dependabot and migrations, otel, the `pyproject.toml` author): see the FAQ in [docs/packs/python.md](docs/packs/python.md#faq).
- The release workflow is skipped. It runs only from `main`. A run started from another branch is skipped on purpose.
- You cannot find `.claude/skills/isolated-review-personal/`. Only personal projects, and client projects with `personal_overlay`, get this skill. Git ignores it, so `git status` does not show it. `/scaffold:update-project` writes it again after an update.
- You update a project that was rendered before v0.1.1. The skills `review` and `review-personal` were renamed to `isolated-review` and `isolated-review-personal`. The update removes the old template-owned `.claude/skills/review/`. A v0.1.1 migration moves an existing `.claude/skills/review-personal/` to the new name and deletes nothing. The migration runs only with `--trust`. The update skill then writes the folder again. If both the old and the new folder exist, the migration leaves the old one. Git no longer ignores the old folder, so `git status` shows it. Delete it yourself.
