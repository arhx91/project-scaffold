.PHONY: lint test test-serial matrix e2e audit ci
# a pack's script is named `{% if ... %}x.py{% endif %}`: ruff's directory walk skips it (no .py suffix), so each
# one is named here and ruff examines it (zero-input rule)
PACK_SCRIPTS := "template/project/scripts/scaffold/{% if 'python' in packs %}bump_tools.py{% endif %}" \
	"template/project/scripts/scaffold/{% if 'dbt' in packs %}dbt_gates.py{% endif %}" \
	"template/project/scripts/scaffold/{% if 'dbt' in packs and (dbt_billed_tier | default(false)) %}dbt_warehouse.py{% endif %}" \
	"template/project/scripts/scaffold/{% if 'dbt' in packs and (orchestration | default('self-hosted')) == 'platform' %}dbt_jobs.py{% endif %}"
lint:
	uv run ruff check $(wildcard scripts) .github/scripts template/project/scripts tests $(PACK_SCRIPTS)
	# template scripts ship into projects whose ruff.toml sets line-length = 120: a long line fails here first
	uv run ruff check --line-length 120 --extend-select E501 template/project/scripts $(PACK_SCRIPTS)
	# the scripts declare Python 3.11, and this repository runs a newer one. E9 is syntax only: a full check for 3.11
	# reports the noqa that the newer Python needs
	uv run ruff check --select E9 --target-version py311 $(wildcard scripts) template/project/scripts $(PACK_SCRIPTS)
	uv run ruff format --check $(wildcard scripts) .github/scripts tests
	# template scripts ship into projects whose ruff.toml sets line-length = 120
	uv run ruff format --check --line-length 120 template/project/scripts $(PACK_SCRIPTS)
test:
	uv run pytest -n auto --dist loadfile -m "not e2e and not matrix"
test-serial:
	uv run pytest -m "not e2e and not matrix"
matrix:
	uv run pytest -m matrix -o addopts="" -n auto --dist loadfile
e2e:
	uv run pytest -m e2e -o addopts=""
audit:
	uv run pre-commit run gitleaks-tree --all-files --hook-stage manual
ci: lint test matrix audit
