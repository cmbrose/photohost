PYTHON ?= python
UV ?= uv
# Releases younger than this are never locked, giving the ecosystem time to
# catch compromised or broken uploads before they reach the images.
COOL_OFF ?= 7 days
LOCK = $(UV) pip compile --python-platform x86_64-unknown-linux-gnu --python-version 3.12 \
	--generate-hashes --exclude-newer "$(COOL_OFF)"
.PHONY: verify verify-contracts verify-sync verify-worker verify-api verify-e2e lock audit
verify:
	$(PYTHON) -m pytest
verify-contracts:
	$(PYTHON) -m pytest tests/test_contracts.py
verify-sync:
	$(PYTHON) -m pytest sync/tests
verify-worker:
	$(PYTHON) -m pytest worker/tests
verify-api:
	$(PYTHON) -m pytest api/tests
verify-e2e:
	$(PYTHON) -m pytest tests/e2e
lock:
	$(LOCK) pyproject.toml -o requirements.lock
	$(LOCK) pyproject.toml --extra ml -c requirements.lock -o requirements-ml.lock
	$(LOCK) requirements-build.in -c requirements-ml.lock -o requirements-build.lock
audit:
	$(UV) tool run pip-audit==2.10.1 --strict --disable-pip --require-hashes -r requirements-ml.lock -r requirements-build.lock
	cd api/frontend && npm audit
