PY := engine/.venv/bin/python
RUFF := uvx ruff@0.17.6

.PHONY: bootstrap check test lint check-adapters verify-install release-dry

bootstrap:
	@./scripts/bootstrap.sh

check: lint test

lint: check-adapters
	@$(RUFF) check --select E9,F --output-format concise engine scripts

check-adapters:
	@node scripts/check_adapters.mjs

test:
	@$(PY) -m pytest engine/tests -q -ra

verify-install:
	@./scripts/verify-install.sh

release-dry:
	@$(PY) scripts/release.py --next
