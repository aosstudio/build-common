# SPDX-License-Identifier: Apache-2.0

.PHONY: check-scripts

check-scripts:
	shellcheck scripts/*.sh
	$(PYTHON) -m ruff format --check scripts
	$(PYTHON) -m ruff check scripts
	$(PYTHON) -m mypy --strict scripts
