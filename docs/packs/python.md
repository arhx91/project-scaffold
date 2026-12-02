# Python pack

The Python pack adds a Python toolchain, settings and logging, a type canary and four `scaffold-python-*` gates to the scaffold core. A gate is a make target that must pass. In this release, the pack is for new projects only: use it with `/scaffold:new-project`.

## What the pack adds

The pack uses these tools:

- uv for packages and environments.
- ruff for lint and format.
- ty as the type checker, pinned to an exact version.
- pytest with pytest-randomly, which runs the tests in random order.
- deptry and `uv audit` for dependency problems.
- structlog for logging and pydantic-settings for settings.

Settings and logging are ready to use:

```python
# src/<pkg>/settings.py is yours. Add fields here.
class Settings(ScaffoldSettings):
    api_base_url: str = "https://api.example.com"
```

```python
# At your entry point, once, before any logger is used. Find REPO_ROOT from the entry point's own file, not the
# working directory (here the entry point is src/<pkg>/__main__.py).
REPO_ROOT = Path(__file__).resolve().parents[2]
configure_logging(Settings(), require_scrub_keys(REPO_ROOT / "scrub_keys.txt"))
log = get_logger(__name__)
log.info("sync_started", source="orders", password="hunter2")  # password is written as "***"
```

Six facts about this setup:

- `ScaffoldSettings` reads `.env` from the working folder, not from the repository root, and gives you `log_level` and `log_format`. If `log_format` is `auto`, the output is readable console text in a terminal and JSON everywhere else. The working folder is a design choice. Start commands from the repository root, or set the values as environment variables.
- `require_scrub_keys` raises an error when `scrub_keys.txt` is missing. Create an empty file if no key needs masking. `load_scrub_keys` still exists and returns an empty set for a missing file, so the call of an existing project keeps working until it switches.
- `scrub_keys.txt` lists the field names that the logger masks: `password`, `secret`, `token`, `authorization` and `api_key`. The logger masks structured fields only. It does not mask a secret inside the message text, or inside the exception text, which JSON logs now carry.
- Python's own handler of an uncaught exception prints the exception text to stderr, past the scrubber. `configure_logging(..., log_uncaught=True)` replaces it in the main thread and in other threads. The log then holds the exception type and the module, line and function of the raise, not the text. The option is off by default, so an existing call keeps Python's own handler. It does not cover a child process, an exception in `__del__` or an asyncio task exception.
- In `src/`, ruff bans `os.environ`, `os.getenv`, `logging.getLogger`, `structlog.configure` and `logfire.configure`. In `src/` and `tests/`, it bans `print()`. Read environment values through `Settings`, and log through `get_logger()`.
- The `observability` answer adds Logfire or a setting for an OpenTelemetry endpoint. See [Questions the pack asks](#questions-the-pack-asks).

To change the settings, edit `src/<pkg>/settings.py`. It is a seed file: the template writes it once and never overwrites it. `Settings` is a subclass of `ScaffoldSettings`.

## The type canary

The type canary is `tests/canary/typegate.py`. A canary is a file that exists only to prove that a check still works. Each marked line in it has a deliberate type error and a `# ty: ignore[...]` comment:

```python
takes_int("not an int")  # ty: ignore[invalid-argument-type]
```

`ty.toml` makes an unused ignore comment an error. Thus the canary fails in two cases:

- If a line becomes well-typed and keeps its comment, ty reports an unused ignore.
- If someone removes a comment, ty reports the type error.

`make scaffold-python-typecheck` and `make scaffold-typecheck` run the canary. `make scaffold-python-test` does not, because pytest does not collect this file.

## Targets

The pack adds four gates. `scaffold.mk` adds each one to the matching `SCAFFOLD_*_TARGETS` list, so `make scaffold-ci` runs them all.

| Target | What it does |
|---|---|
| `scaffold-python-lint` | ruff lint and the ruff format check. |
| `scaffold-python-typecheck` | ty over `src` and `tests`, with the canary. |
| `scaffold-python-test` | pytest in random order. |
| `scaffold-python-audit` | `uv audit` for known vulnerabilities, and deptry for unused or missing dependencies. |

Each target first runs `uv sync --locked`. Then it counts its input files, for example `ruff: 42 files`. If the count is zero, the target fails.

## Questions the pack asks

| Question | What it decides |
|---|---|
| `python_version` | The Python version, written with `uv python pin`. The default is `3.12`. |
| `observability` | Always asked, with no default. `none` adds nothing. `logfire` adds Pydantic Logfire. `otel` adds only the setting `OTEL_EXPORTER_OTLP_ENDPOINT`. |

For a client with `logfire`, the template also renders `<decisions_dir>/0001-logfire-sub-processor.md` with the status "proposed", because Pydantic becomes a sub-processor of the client telemetry. You must make sure that the data processing agreement and the data region are in place.

## Pre-commit hooks and pins

The pack pre-commit hooks run ruff from the project lock file: `uv run --locked ruff check` and `uv run --locked ruff format`. They are `repo: local` hooks inside the `scaffold:python` block of `.pre-commit-config.yaml`. Thus ruff has one version source, `uv.lock`.

Dependabot never bumps a `rev:` inside a scaffold block. A template update rewrites the block, and then the bump is gone without a warning.

Dependabot ignores `ty` and `ruff` in the `uv` ecosystem. When a template release moves their pins, the update runs `uv add --dev <tool>==<pin>`. The update skips a tool that is already at or above the pin. Thus it never lowers a version that you raised by hand.

## Guard exemptions and rules

The pack exempts `tests/canary/` from the suppression scan (`guard-exempt.lines`), because the `ty: ignore` comments of the canary are the test itself. `.py` and `.pyi` files use the core rule: each suppression has `why:` and `until:` on its line. The pack adds one rubric line: each new setting goes through `Settings`.

## FAQ

### The canary is red after a ty bump. What do I do?

This is a real finding: the new ty version changed a diagnostic. Update the canary cases in `tests/canary/typegate.py` from the ty output. Do not delete the canary.

### A migration downgrades a Dependabot bump. Why?

If a template migration adds an existing library again (`uv add <dep>`), it resets the version that Dependabot raised. Thus migrations only add new dependencies or remove retired ones. The exception is the exact-pinned tools, ty and ruff, because Dependabot ignores them. Their migration never lowers a version.

### `observability: otel` gives no traces. Why?

It renders only the setting `OTEL_EXPORTER_OTLP_ENDPOINT`. To add tracing, run `uv add opentelemetry-sdk opentelemetry-exporter-otlp-proto-http`.

### `pyproject.toml` has the wrong author. Why?

`uv init` copies `authors` (name and email) from your git configuration. Correct it before you hand over a client repository.

### Can I adopt the scaffold into my existing Python repository?

Not in this release. The Python pack refuses a repository that already has `pyproject.toml`. Its setup (`uv add`, the settings and logging files) assumes a new project. You can adopt the core with `/scaffold:adopt` and no packs.

### Why is ruff no longer a `ruff-pre-commit` hook?

Since v0.2.0, the hook is in a block that each update rewrites, so a Dependabot bump of its `rev:` is lost without a warning. The local hook uses the ruff version in `uv.lock` instead.
