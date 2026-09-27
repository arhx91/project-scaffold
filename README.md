# project-scaffold

A Claude Code plugin (`scaffold`) and a copier template that start **new** projects with engineering practices enforced by mechanism rather than by instructions to an agent. One git repo is the plugin, its marketplace (`arhx91-scaffold`) and the template.

## What it is

Every generated project gets six practices:

1. **A constitution whose every rule names its enforcement.** `docs/constitution.md` and `docs/rules.project.md`; `scripts/guard.py` rejects a rule without `Enforced by: test(...) | gate(make ...) | permission(...) | review`.
2. **Invariant guard tests and ratchets.** `make guard` checks rule enforcement, the review evidence file and that every suppression carries `why:`/`until:`; project guard tests go in `tests/guards/`, and the type canary in `tests/canary/` proves the type gate still bites.
3. **Gates from commit one behind one `make` interface.** `make ci` runs lint, typecheck, test, guard and audit, locally and in CI alike.
4. **An anti-false-green testing doctrine.** `docs/testing.md`: mutation predictions, presence siblings, broken fixtures built in `tmp_path`.
5. **A read-only reviewer, isolated by mechanism.** The `/isolated-review` skill forks a reviewer agent limited to Read, Grep and Glob, fed the diff and your evidence file. It is not called `/review` because Claude Code's bundled `/review` command always wins over a project skill of that name.
6. **A decision ledger and handover docs.** `docs/decisions/` and `docs/handovers/`, each with a `_template.md`.

v1 ships one stack pack: Python (uv, ruff, ty, pytest-randomly, deptry, structlog, pydantic-settings, `uv audit`).

## Install and update the plugin

```text
/plugin marketplace add arhx91/project-scaffold
/plugin install scaffold@arhx91-scaffold
```

If `/scaffold:new-project` is not listed afterwards, run `/reload-plugins` or start a new Claude Code session. While the repo is private, run `gh auth setup-git` once: copier's `gh:` source always fetches over HTTPS, even when the marketplace added the plugin over SSH.

Pick up a new plugin release with:

```text
/plugin marketplace update arhx91-scaffold
/plugin update scaffold@arhx91-scaffold
```

The plugin version decides the template version: `/scaffold:new-project` renders, and `/scaffold:update-project` updates to, the template release `v<plugin version>`. Updating the plugin is the only way to get a newer template.

Prerequisites on the machine: `uv` and `git`, with HTTPS git credentials for `github.com` while the repo is private (see `gh auth setup-git` above).

## `/scaffold:new-project` walkthrough

The skill interviews you one question at a time, writes the answers to a temp JSON file and runs `scripts/scaffold.py new`, which validates them, runs `git init`, bootstraps the pack (`uv init --package --bare ...`) and renders the template with copier. If validation fails (exit 2) the skill re-asks only the questions named in the errors.

| Question | What it decides |
|---|---|
| `project_name` | Display name. It derives the slug (lowercase, spaces and underscores to hyphens) and the Python package (slug with hyphens to underscores), so it must yield a valid Python identifier: letters, digits, single spaces, hyphens and underscores; not starting with a digit; not a Python keyword. `demo proj` gives package `demo_proj`. |
| `packs` | Stack packs to include. v1: `python`. |
| `audience` | `personal` or `client`. Client repos never receive personal rules; the render matrix greps every client render for personal markers. |
| `agent_layer` | Only asked for `client` (personal is always yes). Yes renders `CLAUDE.md`, `.claude/` (reviewer agent, `/isolated-review` skill, rules, rubric) and `.claude/settings.json`. No gives a tool-neutral repo with no agent files. |
| `claude_commits` | Only asked when the agent layer is on: `never` (default) and `ask` both render the constitution rule "Claude does not commit"; the permission on `Bash(git commit *)` in `.claude/settings.json` is `deny` for `never` and `ask` for `ask` (a personal `settings.local.json` cannot silence the prompts, since deny beats ask beats allow across scopes). `allowed` renders neither. |
| `personal_overlay` | Skill-only, never passed to copier. Only asked for `client` with the agent layer on (default no). Yes writes a gitignored `.claude/skills/isolated-review-personal/` derived from the rendered review skill. Personal projects always get it. |
| `python_version` | Pinned with `uv python pin`; default `3.12`. |
| `observability` | Always asked, no default. `none`; `logfire` (Pydantic Logfire; for `client` the template renders `docs/decisions/0001-logfire-sub-processor.md` with status "proposed", because Pydantic becomes a sub-processor of the client's telemetry: confirm the DPA and data region); `otel` (renders only the `OTEL_EXPORTER_OTLP_ENDPOINT` setting). |
| Project-specific rules | Optional. For each: the rule, why, and how it is enforced. The skill writes them into `docs/rules.project.md` in the guard's format. |
| Run `make ci` after rendering? | Stored as `run_ci` (skill-only). Yes is your up-front approval for the fix-until-green loop. |
| Destination directory | Its parent directory must already exist. |

Without `--ref`, `scaffold.py new` renders tag `v<plugin version>` and first checks that the tag exists (`git ls-remote`); if it does not, it exits 2 before creating anything. To render a specific tag or an unreleased checkout (e.g. a release candidate), the skill adds `--ref <tag-or-HEAD> --src <path>` to `scaffold.py new`.

After rendering, the skill writes only project-owned files (`docs/rules.project.md`, `.claude/rubric.project.md`), installs the git pre-commit hooks with `make hooks`, runs `make ci` if you said yes, hands you a suggested first commit message and tells you to commit it right away (updates need a committed baseline). It never commits. Start your next Claude Code session inside the new project (`cd <dir> && claude`): project skills such as `/isolated-review` load from the directory a session starts in (and its parents).

### What you get

- Run `make hooks` once after cloning: it installs the git pre-commit hooks (gitleaks plus each pack's hooks); they do not run on commit until you do.
- `make help` lists every target that carries a `## comment`; `make ci` (lint typecheck test guard audit) is the definition of done.
- `/isolated-review` (agent layer on): before asking for review, write `.review/evidence.md` with one block per new or changed test (`### test: <id>`, `broken: <what you broke>`, `red: <red output>`). The guard checks its schema whenever the file exists.
- The ty canary in `tests/canary/typegate.py`: each line is deliberately ill-typed with a `# ty: ignore[...]`. Make a line well-typed and keep the comment → red via `unused-ignore-comment`; drop the comment → red via the type error.

## `/scaffold:update-project` walkthrough

1. The working tree must be clean (`git status --porcelain` empty); copier refuses to update a dirty tree, so commit or stash first.
2. The skill asks whether to run `make ci` afterwards (your fix-until-green approval).
3. It creates a branch `scaffold-update-<date>` and runs `scaffold.py update --dest .`, which reads the project's template version from `_commit` in `.copier-answers.yml` and compares it with the plugin version (plugin version = template version):
   - project older: it runs copier update to `v<plugin version>` (`--vcs-ref`), a 3-way merge that leaves inline conflict markers;
   - project equal: "nothing to update" — update the plugin to get a newer template;
   - project newer, `_commit` unreadable, or the plugin's tag not released yet: exit 2 with the reason, and the skill stops.
4. It finds conflicts with `git diff --name-only --diff-filter=U` and `grep -rl '<<<<<<< before updating' .`.
5. After every conflict is resolved, it regenerates `.claude/skills/isolated-review-personal/` if present (`scaffold.py personal-skill --dest .`), then runs `make ci` if approved and hands over a suggested commit message.

**Resolving a pin conflict.** Your project's Dependabot bumped `actions/checkout` in `.github/workflows/ci.yml` while a new template release moved the same line to a different SHA:

```text
<<<<<<< before updating
      - uses: actions/checkout@<sha-A>  # v7.1.0
=======
      - uses: actions/checkout@<sha-B>  # v7.0.2
>>>>>>> after updating
```

Keep the newer version (here the Dependabot side, v7.1.0) and delete the markers. For anything that is not a version pin, the skill shows both sides and asks.

**Abandoning an update:** `git reset; git checkout .`, then run `git clean -d -n` to preview the untracked files, show the list to the user, and let the user run `git clean -d -f` (or `-i`) themselves. `git merge --abort` does not apply, because copier does not leave a merge in progress.

## Ownership and extension points

`template/ownership.yml` is authoritative; every rendered path sits in exactly one class (the render matrix asserts this).

| Class | On `copier update` | Paths |
|---|---|---|
| Template-owned | 3-way merged; extend, never edit | `Makefile`, `.github/**`, `.pre-commit-config.yaml`, `CLAUDE.md`, `.claude/settings.json`, `.claude/agents/**`, `.claude/skills/isolated-review/**`, `.claude/rules/**`, `docs/constitution.md`, `docs/testing.md`, `docs/scaffold.md`, `scripts/**`, `ruff.toml`, `ty.toml`, `pytest.ini`, `src/<pkg>/_scaffold/**`, `tests/canary/**`, `.copier-answers.yml` |
| Project-owned | Rendered once, never touched again | `project.mk`, `docs/rules.project.md`, `.claude/rubric.project.md`, `docs/decisions/**`, `docs/handovers/**`, `README.md`, `scrub_keys.txt`, `src/<pkg>/settings.py`, `tests/conftest.py`, `tests/test_logging_setup.py` |
| Framework-owned | Created by the pack's initializer (`uv init`), never rendered | `pyproject.toml`, `uv.lock`, `.python-version`, `src/<pkg>/__init__.py` |

| To change | Use |
|---|---|
| Make targets | `project.mk` (included by the Makefile; a target with a `## comment` shows in `make help`) |
| Rules and deliberate omissions | `docs/rules.project.md` |
| Review rubric | `.claude/rubric.project.md` |
| Settings | `src/<pkg>/settings.py`, subclassing `ScaffoldSettings` |

## Add-a-pack checklist

1. Create `template/packs/<name>/` with the fragments the contract test requires: `pack.yml`, `questions.yml`, and the eight the core files include for every selected pack: `make.mk.jinja`, `precommit.yml.jinja`, `ci-setup.yml.jinja`, `constitution-rules.md.jinja`, `constitution-omissions.md.jinja`, `doctrine.md.jinja`, `dependabot.yml.jinja` (ecosystem entries only; `github-actions` and `pre-commit` belong to the core file) and `gitignore.lines`. Included fragments end without a trailing newline.
2. `pack.yml`: `name`, `mode` (`in_place` or `subdir`), `bootstrap` commands, `marker` (the file whose presence skips bootstrap), `framework_owned`, `requires`.
3. `questions.yml`: gate every question with `when: "{{ '<name>' in packs }}"`, add the pack's framework-owned paths to `_skip_if_exists`, and never put `_tasks` there (copier keeps the last document's `_tasks`, silently dropping the core ones).
4. Add `<name>` to the `packs` choices in `copier.yml`.
5. Name pack-only template files conditionally: `{% if '<name>' in packs %}file{% endif %}`.
6. Add the pack's framework-owned paths to `framework:` in `template/ownership.yml` and its rendered files to `template:` or `project:`; the ownership invariant (union of `_skip_if_exists` = project + framework) must hold.
7. Add matrix rows in `tests/test_render_matrix.py` and update `test_matrix_size`.
8. Run `make ci` and `make e2e`.

## Release procedure

1. Bump `version` in both `.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json` (plain `X.Y.Z`; tests assert the format and that they agree) and merge to `main`.
2. Immediately after merging, run the `release` workflow from `main` with the version as input (no `v` prefix), e.g. `gh workflow run release.yml --ref main -f version=0.2.0`. The marketplace serves `main`, so until the tag exists a freshly installed plugin has no template to render: `scaffold.py` refuses with "has no template release yet".
3. The workflow runs `make ci` (which asserts both manifests equal the input) and `make e2e`, then creates tag `v<version>` and the GitHub release.

The CI runner image is pinned (`runs-on: ubuntu-24.04` here, `runner_image` in `template/pins.yml` for rendered projects) and bumped by hand: Dependabot does not update `runs-on` labels.

Never tag by hand: the tag is what `/scaffold:new-project` renders, so it must only exist on a commit that passed the release run.

Repo-level targets: `make lint`, `make test`, `make audit` (secret scan of this repo), `make ci` (all three), `make e2e` (end-to-end render plus `make ci` of a real project; needs network).

## Troubleshooting

- **Trust prompt / copier refuses to run tasks.** The template runs `_tasks` (gitignore sync, `uv add`), which copier only allows with `--trust`. The skills pass it; add it when running copier by hand.
- **A pack question is missing from `.copier-answers.yml`.** A silent `!include` miss: `copier.yml` includes `template/packs/*/questions.yml`, and a wrong path or glob includes nothing without an error. The render matrix names it: "pack question ... missing (silent !include miss?)".
- **`/isolated-review` does nothing.** The skill's `allowed-tools` must cover every `` !`cmd` `` it runs; without `allowed-tools: Bash(./scripts/review-diff.sh)` its `!` command is not pre-approved, so the diff never reaches the reviewer. The contract test checks it.
- **Canary red after a ty bump.** A real finding: the new ty changed a diagnostic. Update the canary cases in `tests/canary/typegate.py` from ty's output; never delete the canary.
- **Update conflicts.** Expected on template-owned files you edited instead of extending. Take the template side and re-apply your change through its extension point.
- **Dependabot downgrade trap.** A template migration that re-adds an existing library dependency (`uv add <dep>`) downgrades a Dependabot bump. Migrations only add new dependencies or remove retired ones; exact-pinned tools (ty, ruff) are the exception, since Dependabot ignores them.
- **Dependabot vs `pins.yml` SHA conflicts on update.** Dependabot and the template both bump the SHA-pinned lines in `ci.yml` and `.pre-commit-config.yaml`; when both moved to different SHAs you get a conflict on that line every time. Take the newer.
- **A project rendered from a dirty template tree cannot be updated.** Its `_commit` names a state that exists in no commit, so `copier update` has no base to diff from. Render only from a release tag or a clean commit.
- **copier update refuses a dirty tree.** Commit or stash first.
- **`scaffold.py new` exits 2: "client projects must be rendered from the published template".** A client render with a local `--src` would record your local path in the client's `.copier-answers.yml`; render client projects from `gh:arhx91/project-scaffold` (a release tag).
- **`/scaffold:update-project` says "update the plugin first".** The project was rendered or updated from a newer template than the installed plugin. Run `/plugin marketplace update arhx91-scaffold`, then `/plugin update scaffold@arhx91-scaffold`, and retry.
- **"plugin vX has no template release yet".** The plugin was installed from `main` before the release workflow tagged it. Run the release workflow, or reinstall the released plugin.
- **Re-applying the same template version.** `--ref` does not re-apply a version the project is already on (copier keeps it). Use `copier recopy`, or the abandon steps above and a fresh update.
- **Private repo: `gh:` render fails to clone.** `gh:arhx91/project-scaffold` resolves to `https://github.com/...`, so the machine needs HTTPS git credentials (e.g. `gh auth setup-git`).
- **`make audit` red locally but green in CI.** The secret scan covers the working tree, including git-ignored top-level files such as `.env` (third-party site-packages are allowlisted by gitleaks' default config). A real token in a local `.env` turns it red, by design.
- **First `make audit` is slow or fails offline.** pre-commit fetches the hook repos and bootstraps Go (about 25 s) on the first run, which needs network.
- **`observability: otel` gives no traces.** It renders only the `OTEL_EXPORTER_OTLP_ENDPOINT` setting. Run `uv add opentelemetry-sdk opentelemetry-exporter-otlp-proto-http` when you wire tracing.
- **Release workflow skipped.** It only runs from `main`; a dispatch from another branch is skipped on purpose.
- **Wrong author in `pyproject.toml`.** `uv init` copies `authors` (name and email) from your git config. Check it before handing a client repo over.
- **Where is `.claude/skills/isolated-review-personal/`?** Personal projects (and client projects with `personal_overlay`) get this gitignored skill, derived from the rendered review skill; `/scaffold:update-project` regenerates it after an update.
- **Updating a project rendered before v0.1.1.** The skills were renamed from `review`/`review-personal` to `isolated-review`/`isolated-review-personal`. `copier update` removes the old template-owned `.claude/skills/review/`, and a v0.1.1 migration (runs only with `--trust`) moves an existing `.claude/skills/review-personal/` to the new name and renames its `name:` line, without deleting anything; the update skill's step 6 regenerates it. If both the old `.claude/skills/review-personal/` and the new directory exist, the migration leaves the old one alone (it is no longer git-ignored, so `git status` shows it) — delete it yourself.
