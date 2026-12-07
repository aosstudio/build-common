# SPDX-License-Identifier: Apache-2.0

.PHONY: check-scripts

BUILD_COMMON_LOCK_CHECKER := $(dir $(lastword $(MAKEFILE_LIST)))../scripts/check-lock-sha256.py

check-scripts:
ifneq ($(wildcard locks/*.json),)
	$(PYTHON) "$(BUILD_COMMON_LOCK_CHECKER)" locks/*.json
endif
	shellcheck scripts/*.sh
	$(PYTHON) -m ruff format --check scripts
	$(PYTHON) -m ruff check scripts
	$(PYTHON) -m mypy --strict scripts
