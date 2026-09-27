# project-scaffold

project-scaffold starts new software projects with quality checks already in place. It has two parts that live in one git repository:

- A Claude Code plugin named `scaffold`. It gives you two commands: `/scaffold:new-project` and `/scaffold:update-project`.
- A copier template. Copier is a tool that renders a project from a template and can later merge template changes into that project.

The same repository is also the plugin marketplace `arhx91-scaffold`, which is the place Claude Code installs the plugin from.

v1 supports Python projects only. The dbt and TypeScript packs are still to be built.

## Why this project exists

A rule that lives only as text gets forgotten. "Always write a test" in a README or in `CLAUDE.md` is advice. An agent or a person can skip it, and nothing tells you. This scaffold turns such rules into mechanisms. A mechanism is a check that fails on its own, for example a `make` target that turns red.

Here is the difference in one example. Many projects have the rule "every lint suppression must explain itself". In this scaffold, the rule is also a check. If a file contains a bare suppression comment, `make guard` fails:

```text
$ make guard
GUARD: src/demo/sync.py:14: suppression without why:/until:
review-only rules: 5
make: *** [guard] Error 1
```

The fix is a reason (`why:`) and an end condition (`until:`) on the same line:

```python
except Exception:  # noqa: BLE001  why: the vendor SDK raises bare Exception  until: SDK 3.0 (issue #42)
```

The practices come from a study of a colleague's repository. The design spec, which is kept outside this repository, lists the decisions. This scaffold is for new projects only. It does not retrofit an existing repository.

## When to use it

Use `/scaffold:new-project` at the moment you create a new repository that will be maintained. The checks cost setup time and some friction on every commit. That cost pays back when a project lives for weeks or longer, when another person inherits it, or when an agent writes much of the code.

| Situation | Use the scaffold? | Why |
|---|---|---|
| A new Python tool, CLI, service or LLM backend that you will maintain | Yes, `audience: personal` | You get the full agent layer, the personal review skill and every gate from the first commit. |
| A new Python repository for a client, and the client team will inherit it | Yes, `audience: client` | The client gets the core, which works without Claude Code. The agent layer (`CLAUDE.md` and `.claude/`) is optional, and personal rules never enter the repository. |
| A client repository that you build with Claude Code, but the client does not use it | Yes, `client` with `agent_layer: yes` and `personal_overlay: yes` | You keep your review skill on your machine, and git ignores it. |
| A project where an agent writes most of the code | Yes, with the agent layer on and `claude_commits: never` or `ask` | The guard, the isolated reviewer and the commit permission catch much of what an agent skips. The commit permission is not a lock: an agent can work around it. |
| An experiment that you expect to grow into a tool | Yes, at the start | The scaffold cannot retrofit a repository later. To use it, you must start a new repository. |
| An existing repository | No | The scaffold renders new projects only. An update needs a first render as its starting point. |
| A dbt project or a TypeScript or Next.js app | Not yet | v1 ships only the Python pack. The dbt and TypeScript packs come later. |
| A one-off script, a notebook or a spike of a few hours | No | The gates cost more than they protect. For a script, put the dependencies inline and run it with `uv run --script`. |
| A client that requires its own template or CI standard | No, or only after agreement | Template-owned files such as the Makefile and CI workflow conflict with a mandated standard. |
| A machine without `uv`, `git` or `make`, for example a locked-down client laptop | No | These tools are prerequisites. |

Use `/scaffold:update-project` after you install a new plugin release, to bring an existing scaffolded project to the new template version. Start on your main branch with a clean, committed tree. The skill creates its update branch from the current commit, so an update that you start on a feature branch also carries the unmerged work of that branch.

## What a new project gets

Every generated project gets six practices. The Python pack adds its tools. The sections below explain each practice with an example.

### 1. A constitution in which every rule names its enforcement

`docs/constitution.md` holds the template rules. `docs/rules.project.md` holds your own rules. Each rule is one line that starts with `- **` under the `## Rules` heading, and it ends with `Enforced by:` and one of four references:

| Reference | Meaning | What `make guard` requires |
|---|---|---|
| `test(<path>)` | A test file enforces the rule. | The file exists. |
| `gate(make <target>)` | A make target enforces the rule. | The target exists in `Makefile` or a top-level `*.mk` file. |
| `permission(<rule>)` | A Claude Code permission enforces the rule. | The rule is in `permissions.deny` or `permissions.ask` in `.claude/settings.json`. |
| `review` | Only a human or reviewer agent enforces the rule. | Nothing. The guard counts these and prints `review-only rules: N`. |

Example of a project rule:

```markdown
- **Every CLI command logs its start and end.** Without it, a failed run leaves no trace. Enforced by: test(tests/guards/test_cli_logging.py).
```

If the test file does not exist yet, `make guard` fails with `GUARD: docs/rules.project.md: test path missing: tests/guards/test_cli_logging.py`. A rule that is not written in this format (for example, a line without `- **`) is not read by the guard. The count of review-only rules shows how much of the constitution depends on attention instead of on a mechanism.

### 2. Guard tests and a type canary

A guard test protects a rule of the project, not a feature. `make guard` runs `scripts/guard.py`, which does three things:

1. It makes sure that each rule reference resolves, as described above.
2. If `.review/evidence.md` exists, it makes sure that the file follows the evidence format (see practice 5).
3. It makes sure that every suppression comment (`noqa`, `type: ignore`, `ty: ignore`, `eslint-disable`) on a tracked or new file has both `why:` and `until:` on the same line. Only `tests/canary/` is exempt.

Put your own guard tests in `tests/guards/`. The template does not create this folder and ships no ratchet. A ratchet is a test that lets a count go down but never up, for example the number of suppressions.

The type canary is `tests/canary/typegate.py`. A canary is a file that exists only to prove that a check still works. Each marked line in it is deliberately wrong and carries a `# ty: ignore[...]` comment:

```python
takes_int("not an int")  # ty: ignore[invalid-argument-type]
```

`ty.toml` makes an unused ignore comment an error. So the canary goes red in two cases. If a line becomes well-typed and keeps its comment, ty reports an unused ignore. If a comment is removed, ty reports the type error. `make typecheck` runs the canary. `make test` does not, because pytest does not collect this file.

### 3. Gates from the first commit, behind one make interface

`make ci` is the definition of done. It runs `lint`, `typecheck`, `test`, `guard` and `audit`. CI runs `uv sync --locked` and then the same `make ci`, so your laptop and GitHub Actions run the same gates. `make help` lists every target that has a `## comment`. For a Python project, it lists these targets. The descriptions here are shortened:

| Target | What it does |
|---|---|
| `ci` | Everything CI runs. |
| `lint`, `typecheck`, `test` | Run that step for every pack. |
| `audit` | `core-audit` plus the audit of each pack. |
| `help` | Lists the targets. |
| `guard` | Constitution, evidence and suppression guard. |
| `hooks` | Installs the git pre-commit hooks. Run it once after cloning. |
| `core-audit` | Secret scan of the working tree with gitleaks. |
| `python-lint` | ruff lint and format check. |
| `python-typecheck` | ty over `src` and `tests`, including the canary. |
| `python-test` | pytest in random order. |
| `python-audit` | `uv audit` for known vulnerabilities and deptry for unused or missing dependencies. |

The pre-commit hooks do not run until you run `make hooks`. They run gitleaks on each commit plus each pack's hooks.

`.github/` also holds a Dependabot configuration and a pull request template. Dependabot proposes weekly bumps of the actions, the pre-commit hooks and the uv packages. The pull request template has a checklist for mutation evidence, decision records and a green `make ci`.

### 4. A testing doctrine against false greens

A false green is a test that passes but does not prove that the code works. `docs/testing.md` describes these defenses, among others:

- A mutation prediction. Before you trust a test, you break the code on purpose and watch the test turn red. Then you restore the code and watch it turn green.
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

The `/isolated-review` skill starts a reviewer agent in a separate context. That agent can use only Read, Grep and Glob, so it cannot change your code. It is not named `/review`, because Claude Code's built-in `/review` command always wins over a project skill with that name.

The reviewer gets its input from `scripts/review-diff.sh`. The script sends three things:

- The diff between your branch and its merge base with `main` (or `master`).
- Each new untracked file that git does not ignore.
- The evidence file `.review/evidence.md`. If the file is missing, the reviewer sees `NO EVIDENCE FILE`.

Before you ask for a review, write one evidence block for each new or changed test:

```markdown
### test: tests/test_orders.py::test_rejects_negative_amount
broken: removed the `amount < 0` check in src/demo/orders.py
red: FAILED tests/test_orders.py::test_rejects_negative_amount - DID NOT RAISE ValueError
```

The guard accepts only `### test:`, `broken:` and `red:` lines in this file. The reviewer compares the evidence with the diff and ends with a verdict. Personal projects also get `/isolated-review-personal`, a copy of the skill that is ignored by git and runs the reviewer on the Fable model.

### 6. A decision ledger and handover documents

`docs/decisions/` holds one short record per decision (an ADR, architecture decision record). A reversed decision is marked as superseded and is not deleted, because you need the reason for the reversal most later. `docs/handovers/` holds notes that let a new session, or a new person, continue the work. Both folders have a `_template.md`.

### Python pack

v1 ships one stack pack, Python. It uses these tools:

- uv for packages and environments.
- ruff for lint and format.
- ty as the type checker, pinned to an exact version.
- pytest with pytest-randomly, which runs the tests in random order.
- deptry and `uv audit` for dependency problems.
- structlog for logging and pydantic-settings for settings.

Settings and logging come ready to use:

```python
# src/<pkg>/settings.py is yours. Add fields here.
class Settings(ScaffoldSettings):
    api_base_url: str = "https://api.example.com"
```

```python
# At your entry point, once, before any logger is used:
configure_logging(Settings(), load_scrub_keys(Path("scrub_keys.txt")))
log = get_logger(__name__)
log.info("sync_started", source="orders", password="hunter2")  # password is written as "***"
```

Four facts about this setup:

- `ScaffoldSettings` reads `.env` and gives you `log_level` and `log_format`. The value `auto` for `log_format` means readable console output in a terminal and JSON everywhere else.
- `scrub_keys.txt` lists the field names that are masked: `password`, `secret`, `token`, `authorization` and `api_key`. The scrub works on structured fields only. A secret inside the message text is not masked.
- ruff bans `os.environ`, `os.getenv`, `logging.getLogger`, `structlog.configure` and `logfire.configure` in `src/`, and `print()` in `src/` and `tests/`. Values from the environment go through `Settings`, and logging goes through `get_logger()`.
- The `observability` answer adds Logfire or an OpenTelemetry endpoint setting. See the question table below.

## Install and update the plugin

Your machine needs `uv`, `git` and `make`. While the repository is private, git also needs HTTPS credentials for `github.com`.

Install the plugin in Claude Code:

```text
/plugin marketplace add arhx91/project-scaffold
/plugin install scaffold@arhx91-scaffold
```

If `/scaffold:new-project` does not show up after the install, run `/reload-plugins` or start a new Claude Code session. While the repository is private, run `gh auth setup-git` once. The marketplace can use SSH, but copier always fetches the `gh:` source over HTTPS.

To get a new plugin release, run:

```text
/plugin marketplace update arhx91-scaffold
/plugin update scaffold@arhx91-scaffold
```

The plugin version decides the template version. `/scaffold:new-project` renders the template release `v<plugin version>`, and `/scaffold:update-project` updates to it. So with the plugin, you get a newer template by updating the plugin. Two paths bypass this rule on purpose: the `--ref` option of `scaffold.py`, and a manual `copier update`, which takes the newest release.

## `/scaffold:new-project` walkthrough

The skill asks you one question at a time. It writes your answers to a temporary JSON file and runs `scripts/scaffold.py new`. That script does five things in order:

1. It makes sure that your answers are valid. If an answer is not valid (exit code 2), the skill asks again only the questions that the errors name.
2. It makes sure that the template release `v<plugin version>` exists (`git ls-remote`). If the tag is missing or the remote cannot be reached, it stops with exit code 2 before it creates anything.
3. It runs `git init` and the pack bootstrap (`uv init --package --bare`, `uv python pin`, an empty `src/<pkg>/__init__.py`).
4. It renders the template with copier. Copier then adds the dependencies and writes the managed block of `.gitignore`.
5. For a personal project, or if `personal_overlay` is yes, it writes the `/isolated-review-personal` skill.

| Question | What it decides |
|---|---|
| `project_name` | The display name. It gives the slug (lowercase, with spaces and underscores changed to hyphens) and the Python package (the slug with hyphens changed to underscores). The package must be a valid Python identifier: `demo proj` gives `demo_proj`. Leading digits, Python keywords, tabs and double spaces are refused. |
| `packs` | The stack packs. In v1, only `python`. |
| `audience` | `personal` or `client`. A client repository never receives personal rules. The render tests search every client render for personal markers. |
| `agent_layer` | Asked only for `client`. For personal projects the answer is always yes. Yes renders `CLAUDE.md` and `.claude/` (reviewer agent, `/isolated-review` skill, rules, rubric and `settings.json`). No gives a repository without agent files. |
| `claude_commits` | Asked only when the agent layer is on. `never` (the default) and `ask` both add the constitution rule "Claude does not commit". `.claude/settings.json` then contains a `deny` or an `ask` permission on `Bash(git commit *)`, and nothing else. A personal `settings.local.json` cannot remove these prompts, because deny wins over ask, and ask wins over allow. `allowed` adds neither. |
| `personal_overlay` | Asked only for `client` with the agent layer on (default no). Yes writes the git-ignored `/isolated-review-personal` skill. Personal projects always get it. This answer goes to the skill only, not to copier. |
| `python_version` | Written with `uv python pin`. The default is `3.12`. |
| `observability` | Always asked, with no default. `none`. `logfire` adds Pydantic Logfire. For a client, it also renders `docs/decisions/0001-logfire-sub-processor.md` with status "proposed", because Pydantic becomes a sub-processor of the client's telemetry. You must make sure that the data processing agreement and the data region are in place. `otel` adds only the setting `OTEL_EXPORTER_OTLP_ENDPOINT`. |
| Project rules | Optional. For each rule, you give the rule, the reason and the enforcement. The skill writes them to `docs/rules.project.md` in the guard format. |
| Run `make ci` after rendering? | If you say yes, you approve in advance that the skill fixes and reruns until `make ci` is green. |
| Destination directory | The parent directory must exist. |

After the render, the skill does these steps:

1. It writes only project-owned files (`docs/rules.project.md` and `.claude/rubric.project.md`).
2. It runs `make hooks`.
3. If you said yes, it runs `make ci`.
4. It gives you a suggested first commit message and tells you to commit now. An update needs a committed starting point. The skill never commits.

Start your next Claude Code session inside the new project (`cd <dir> && claude`). Claude Code loads project skills such as `/isolated-review` from the directory where the session starts and its parents.

`scaffold.py new` has three options for testing and development. The skill adds them only on your request:

- `--dry-run` prints each step (git init, bootstrap, copier) without running it. The tag check still runs first.
- `--ref <tag-or-HEAD> --src <path>` renders a specific tag or an unreleased local checkout, for example a release candidate.
- `--allow-local-src` lets a client project render from a local `--src`. Without it, the script refuses, because the local path is recorded in the client's `.copier-answers.yml`. Use it for tests only.

### A first session in a new project

This example shows the normal loop for a small change:

1. Run `make help` to see the targets.
2. Write a test and the code. Break the code on purpose, see the test turn red, and restore the code.
3. Write the red output as a block in `.review/evidence.md`.
4. Run `make ci` until it is green.
5. Run `/isolated-review` and read the verdict.
6. If you made a decision with alternatives, add a record in `docs/decisions/`.
7. Commit.

## `/scaffold:update-project` walkthrough

1. The working tree must be clean (`git status --porcelain` shows nothing). Copier refuses to update a dirty tree, so commit or stash first.
2. The skill asks whether to run `make ci` afterwards. A yes approves the fix-and-rerun loop.
3. It creates a branch `scaffold-update-<YYYYMMDD>` and runs `scaffold.py update --dest .`. The script reads the template version of the project from `_commit` in `.copier-answers.yml`. It compares that version with the plugin version (plugin version = template version):
   - If the project is older, it runs copier update to `v<plugin version>` with `--vcs-ref`. This is a 3-way merge that can leave conflict markers in files.
   - If the project is at the same version, it prints "nothing to update" and the skill stops. Update the plugin to get a newer template.
   - In four cases, it exits with code 2 and a reason, and the skill stops: the project is newer than the plugin, `.copier-answers.yml` is missing, `_commit` is unreadable, or the tag of the plugin version does not exist or cannot be reached.
   - When the skill stops, it switches back and deletes the empty update branch.
4. It finds conflicts with `git diff --name-only --diff-filter=U` and `grep -rl '<<<<<<< before updating' .`.
5. After you resolve every conflict, the skill finishes. If `.claude/skills/isolated-review-personal/` exists, it writes that folder again (`scaffold.py personal-skill --dest .`). If you approved it, it runs `make ci`. Then it gives you a suggested commit message.

`scaffold.py update` has two more options. `--dry-run` prints the copier command only. `--ref <tag>` updates to a specific release, even if the project is already at the plugin version.

A typical conflict is a version pin. Suppose that Dependabot bumped `actions/checkout` in `.github/workflows/ci.yml` of your project, and a new template release moved the same line to a different SHA:

```text
<<<<<<< before updating
      - uses: actions/checkout@<sha-A>  # v7.1.0
=======
      - uses: actions/checkout@<sha-B>  # v7.0.2
>>>>>>> after updating
```

Keep the newer version (here the Dependabot side, v7.1.0) and delete the markers. If a conflict is not about a version pin, the skill shows you both sides and asks.

To abandon an update, run `git reset; git checkout .` first. Then run `git clean -d -n` to list the untracked files that the update created, read the list, and remove them yourself with `git clean -d -f` (or `-i`). `git merge --abort` does not apply, because copier does not leave a merge in progress.

## Ownership and extension points

Each file belongs to one owner. When you run an update, the owner decides what happens to the file. `template/ownership.yml` is the source of this table, and the render tests make sure that every rendered file is in exactly one class.

| Class | On an update | Files |
|---|---|---|
| Template-owned | Merged with the new template version. Extend these files, but do not edit them. | `Makefile`, `.github/**`, `.pre-commit-config.yaml`, `CLAUDE.md`, `.claude/settings.json`, `.claude/agents/**`, `.claude/skills/isolated-review/**`, `.claude/rules/**`, `docs/constitution.md`, `docs/testing.md`, `docs/scaffold.md`, `scripts/**`, `ruff.toml`, `ty.toml`, `pytest.ini`, `src/<pkg>/_scaffold/**`, `tests/canary/**`, `.copier-answers.yml` |
| Project-owned | Rendered once and never changed by an update. | `project.mk`, `docs/rules.project.md`, `.claude/rubric.project.md`, `docs/decisions/**`, `docs/handovers/**`, `README.md`, `scrub_keys.txt`, `src/<pkg>/settings.py`, `tests/conftest.py`, `tests/test_logging_setup.py` |
| Framework-owned | Created by the pack bootstrap and never rendered. | `pyproject.toml`, `uv.lock`, `.python-version`, `src/<pkg>/__init__.py` |

Two files are outside these classes:

- `.gitignore` is shared. The block between `# >>> scaffold >>>` and `# <<< scaffold <<<` belongs to the template, and `scripts/sync_gitignore.py` rewrites it on every render and update. Put your own lines outside the block.
- `.claude/skills/isolated-review-personal/` is written by `scaffold.py`, not by copier, and git ignores it.

To change the behavior of a template-owned file, use its extension point:

| To change | Use |
|---|---|
| Make targets | `project.mk`. The Makefile includes it, and a target with a `## comment` shows in `make help`. |
| Rules and deliberate omissions | `docs/rules.project.md` |
| Review rubric | `.claude/rubric.project.md` |
| Settings | `src/<pkg>/settings.py`, as a subclass of `ScaffoldSettings` |

## Add-a-pack checklist

1. Create `template/packs/<name>/` with the files that the contract test requires: `pack.yml`, `questions.yml`, and the eight fragments that the core files include for each selected pack. These are `make.mk.jinja`, `precommit.yml.jinja`, `ci-setup.yml.jinja`, `constitution-rules.md.jinja`, `constitution-omissions.md.jinja`, `doctrine.md.jinja`, `dependabot.yml.jinja` (ecosystem entries only, because `github-actions` and `pre-commit` belong to the core file) and `gitignore.lines`. By convention, an included fragment ends without a trailing newline.
2. In `pack.yml`, set `name`, `mode` (`in_place` or `subdir`), `bootstrap` (the commands), `marker` (the file whose presence skips the bootstrap), `framework_owned` and `requires`. `scaffold.py` uses `mode`, `bootstrap` and `marker`. The other fields are documentation only.
3. In `questions.yml`, gate every question with `when: "{{ '<name>' in packs }}"`. Add the framework-owned and project-owned paths of the pack to `_skip_if_exists`. Do not put `_tasks` in this file, because copier keeps only the `_tasks` of the last document and silently drops the core tasks.
4. Add `<name>` to the `packs` choices in `copier.yml`.
5. Name each file that belongs only to the pack with a condition: `{% if '<name>' in packs %}file{% endif %}`.
6. In `template/ownership.yml`, add the framework-owned paths of the pack to `framework:` and its rendered files to `template:` or `project:`. The union of `_skip_if_exists` must equal the project-owned plus the framework-owned paths, or the contract test fails.
7. Add matrix rows in `tests/test_render_matrix.py` and update `test_matrix_size`.
8. Run `make ci` and `make e2e`.

## Release procedure

1. Set the same `version` in `.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json`, as plain `X.Y.Z`. The tests make sure that the two files agree. Merge to `main`.
2. Immediately after merging, run the `release` workflow from `main` with the version as input, without the `v` prefix: `gh workflow run release.yml --ref main -f version=0.2.0`. The marketplace serves `main`, so a plugin installed before the tag exists has no template to render. `scaffold.py` then refuses with "has no template release yet".
3. The workflow runs `make ci`, which makes sure that both manifests match the input, and `make e2e`. Then it creates the tag `v<version>` and the GitHub release.

Do not create a tag by hand. `/scaffold:new-project` renders the tag, so the tag must exist only on a commit that passed the release run.

The CI runner image is pinned to `ubuntu-24.04` in this repository and through `runner_image` in `template/pins.yml` for generated projects. Dependabot does not update `runs-on` labels, so you bump the runner by hand.

The repository has its own make targets:

- `make lint` runs ruff on the repository and a format check on the template scripts.
- `make test` runs the unit, contract and render tests, plus actionlint, zizmor and a pre-commit configuration check.
- `make audit` runs a secret scan of this repository.
- `make ci` runs these three.
- `make e2e` renders two real projects (personal on Python 3.14, and client without the agent layer) and runs their `make ci`. It also tests these items:
  - the canary mutations
  - a planted secret, which must turn the audit red
  - the `.gitignore` block and `make hooks`
  - a real update from v0.1.0

  `make e2e` needs network access.

## Troubleshooting

- Copier asks for trust or refuses to run tasks. The template runs `_tasks` (the `.gitignore` sync and `uv add`), and copier runs them only with `--trust`. `scaffold.py` passes it. If you run copier by hand, add it yourself.
- A pack question is missing from `.copier-answers.yml`. This is a silent `!include` miss. `copier.yml` includes `template/packs/*/questions.yml`, and a wrong path or glob includes nothing without an error. The render tests name it: "pack question ... missing (silent !include miss?)".
- `/isolated-review` does nothing. The `allowed-tools` of the skill must cover every `` !`cmd` `` that it runs. Without `allowed-tools: Bash(./scripts/review-diff.sh)`, the diff never reaches the reviewer. The contract test covers this.
- The canary is red after a ty bump. This is a real finding: the new ty version changed a diagnostic. Update the canary cases in `tests/canary/typegate.py` from the ty output. Do not delete the canary.
- An update gives conflicts. This is expected on template-owned files that you edited instead of extending. Take the template side and apply your change again through its extension point.
- A migration downgrades a Dependabot bump. If a template migration adds an existing library again (`uv add <dep>`), it resets the version that Dependabot raised. Migrations therefore only add new dependencies or remove retired ones. The exception is the exact-pinned tools (ty and ruff), because Dependabot ignores them.
- An update always conflicts on a SHA pin. Dependabot and the template both bump the action SHAs in `ci.yml` and the ruff hook in `.pre-commit-config.yaml`. The gitleaks hook is not affected, because Dependabot ignores it. If both moved a line to different SHAs, take the newer.
- A project rendered from a dirty template tree cannot be updated. Its `_commit` names a state that is in no commit, so copier has no base to compare with. Render only from a release tag or a clean commit.
- `scaffold.py new` exits with code 2 and "client projects must be rendered from the published template". A client render from a local `--src` records your local path in `.copier-answers.yml`. Render client projects from `gh:arhx91/project-scaffold`.
- `/scaffold:update-project` says "update the plugin first". The project was rendered or updated from a newer template than the installed plugin. Run `/plugin marketplace update arhx91-scaffold`, then `/plugin update scaffold@arhx91-scaffold`, and try again.
- The error "plugin vX has no template release yet" shows. The plugin was installed from `main` before the release workflow created the tag. Run the release workflow, or install the released plugin again.
- The error "could not check ... (git ls-remote exit N)" shows. The script did not reach the remote. Make sure that you have network access and HTTPS git credentials.
- You want to apply the same template version again. `--ref` does not apply a version that the project already has, because copier keeps it. Use `copier recopy`, or abandon the update as described above and start a new one.
- A `gh:` render cannot clone the private repository. `gh:arhx91/project-scaffold` resolves to `https://github.com/...`, so git needs HTTPS credentials (for example through `gh auth setup-git`).
- `make audit` is red on your machine but green in CI. The secret scan covers the working tree, including files that git ignores, such as `.env`. A real token in a local `.env` turns it red. This is intended.
- The first `make audit` is slow or fails offline. On the first run, pre-commit downloads the hook repositories and installs Go, which needs network access.
- `observability: otel` gives no traces. It renders only the setting `OTEL_EXPORTER_OTLP_ENDPOINT`. When you add tracing, run `uv add opentelemetry-sdk opentelemetry-exporter-otlp-proto-http`.
- The release workflow is skipped. It runs only from `main`. A run started from another branch is skipped on purpose.
- `pyproject.toml` has the wrong author. `uv init` copies `authors` (name and email) from your git configuration. Look at it before you hand over a client repository.
- You cannot find `.claude/skills/isolated-review-personal/`. Personal projects, and client projects with `personal_overlay`, get this skill. Git ignores it, so `git status` does not show it. `/scaffold:update-project` writes it again after an update.
- You update a project that was rendered before v0.1.1. The skills `review` and `review-personal` were renamed to `isolated-review` and `isolated-review-personal`. The update removes the old template-owned `.claude/skills/review/`. A v0.1.1 migration moves an existing `.claude/skills/review-personal/` to the new name and deletes nothing. The migration runs only with `--trust`. The update skill then writes the folder again. If both the old and the new folder exist, the migration leaves the old one. Git no longer ignores the old folder, so `git status` shows it. Delete it yourself.
