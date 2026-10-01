# Python pack

The Python pack adds a Python toolchain, settings and logging, a type canary and four `scaffold-python-*` gates to the scaffold's core. In this release it is for new projects only: use it with `/scaffold:new-project`.

## What the pack adds

The pack uses these tools:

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
- The `observability` answer adds Logfire or an OpenTelemetry endpoint setting. See [Questions the pack asks](#questions-the-pack-asks).

To change the settings, edit `src/<pkg>/settings.py`. It is a seed file: the project owns it, and `Settings` is a subclass of `ScaffoldSettings`.

## The type canary

The type canary is `tests/canary/typegate.py`. A canary is a file that exists only to prove that a check still works. Each marked line in it is deliberately wrong and carries a `# ty: ignore[...]` comment:

```python
takes_int("not an int")  # ty: ignore[invalid-argument-type]
```

`ty.toml` makes an unused ignore comment an error. So the canary goes red in two cases. If a line becomes well-typed and keeps its comment, ty reports an unused ignore. If a comment is removed, ty reports the type error. `make scaffold-python-typecheck` runs the canary, and so does `make scaffold-typecheck`. `make scaffold-python-test` does not, because pytest does not collect this file.

## Targets

The pack adds four gates. `scaffold.mk` adds each one to the matching `SCAFFOLD_*_TARGETS` list, so `make scaffold-ci` runs them all.

| Target | What it does |
|---|---|
| `scaffold-python-lint` | ruff lint and format check. |
| `scaffold-python-typecheck` | ty over `src` and `tests`, including the canary. |
| `scaffold-python-test` | pytest in random order. |
| `scaffold-python-audit` | `uv audit` for known vulnerabilities and deptry for unused or missing dependencies. |

Each target first runs `uv sync --locked`. Then it counts its input files, for example `ruff: 42 files`, and fails at zero.

## Questions the pack asks

| Question | What it decides |
|---|---|
| `python_version` | Written with `uv python pin`. The default is `3.12`. |
| `observability` | Always asked, with no default. `none`. `logfire` adds Pydantic Logfire. For a client, it also renders `<decisions_dir>/0001-logfire-sub-processor.md` in the decisions folder with status "proposed", because Pydantic becomes a sub-processor of the client's telemetry. You must make sure that the data processing agreement and the data region are in place. `otel` adds only the setting `OTEL_EXPORTER_OTLP_ENDPOINT`. |

## Pre-commit hooks and pins

The pack's pre-commit hooks run ruff from the project's own lock file: `uv run --locked ruff check` and `uv run --locked ruff format`. They are `repo: local` hooks inside the `scaffold:python` block of `.pre-commit-config.yaml`. So ruff has one version source, `uv.lock`. Dependabot never bumps a `rev:` inside a scaffold block, because a template update rewrites the block and would silently undo that bump.

Dependabot ignores `ty` and `ruff` in the `uv` ecosystem. When a template release moves their pins, the update runs `uv add --dev <tool>==<pin>`. It skips a tool that is already at or above the pin, so a version you raised by hand is never lowered.

## Guard exemptions and rules

The pack exempts `tests/canary/` from the suppression scan (`guard-exempt.lines`): the canary's `ty: ignore` comments are the test itself. `.py` and `.pyi` files use the core rule: every suppression has `why:` and `until:` on its line. The pack adds one rubric line: new config goes through `Settings`.

## FAQ

### The canary is red after a ty bump. What do I do?

This is a real finding: the new ty version changed a diagnostic. Update the canary cases in `tests/canary/typegate.py` from the ty output. Do not delete the canary.

### A migration downgrades a Dependabot bump. Why?

If a template migration adds an existing library again (`uv add <dep>`), it resets the version that Dependabot raised. Migrations therefore only add new dependencies or remove retired ones. The exception is the exact-pinned tools (ty and ruff), because Dependabot ignores them. Their migration never lowers a version.

### `observability: otel` gives no traces. Why?

It renders only the setting `OTEL_EXPORTER_OTLP_ENDPOINT`. When you add tracing, run `uv add opentelemetry-sdk opentelemetry-exporter-otlp-proto-http`.

### `pyproject.toml` has the wrong author. Why?

`uv init` copies `authors` (name and email) from your git configuration. Look at it before you hand over a client repository.

### Can I adopt the scaffold into my existing Python repository?

Not in this release. The python pack refuses a repository that already has `pyproject.toml`, because its setup (`uv add`, the settings and logging files) assumes a new project. You can adopt the core with `/scaffold:adopt` and no packs.

### Why is ruff no longer a `ruff-pre-commit` hook?

Up to v0.1.3 the hook was pinned by a `rev:` that Dependabot bumped. Since v0.2.0 the hook lives in a block that every update rewrites, so a bump there would be undone without a warning. The local hook uses the ruff version in `uv.lock` instead.
