.PHONY: lint test e2e audit ci
lint:
	uv run ruff check $(wildcard scripts) template/project/scripts tests
	uv run ruff format --check $(wildcard scripts) tests
	# template scripts ship into projects whose ruff.toml sets line-length = 120
	uv run ruff format --check --line-length 120 template/project/scripts
test:
	uv run pytest
e2e:
	uv run pytest -m e2e -o addopts=""
audit:
	uv run pre-commit run gitleaks-tree --all-files --hook-stage manual
ci: lint test audit
