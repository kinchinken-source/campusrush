.PHONY: local-start local-stop test demo hotspot baseline lint
PYTHON := .venv/bin/python
RUN_LABEL ?= $(shell date -u +%Y%m%dT%H%M%SZ)

local-start:
	$(PYTHON) scripts/local_db.py start
	.venv/bin/alembic upgrade head
	$(PYTHON) -m scripts.seed
	$(PYTHON) scripts/local_api.py start

local-stop:
	$(PYTHON) scripts/local_api.py stop
	$(PYTHON) scripts/local_db.py stop

test:
	$(PYTHON) scripts/create_test_db.py
	mkdir -p evidence/phase2/test-$(RUN_LABEL)
	.venv/bin/pytest -v --junitxml=evidence/phase2/test-$(RUN_LABEL)/pytest.xml

demo:
	$(PYTHON) -m scripts.demo

hotspot:
	$(PYTHON) -m scripts.hotspot

baseline:
	$(PYTHON) -m scripts.run_locust

lint:
	.venv/bin/ruff check .
	.venv/bin/ruff format --check .

.PHONY: matrix container-test phase2-demo
matrix:
	MATRIX_OUTPUT=evidence/phase2/matrix-$(RUN_LABEL) $(PYTHON) -m scripts.benchmark_matrix

container-test:
	PODMAN_COMPOSE_PROVIDER="$(CURDIR)/.venv/bin/podman-compose" DB_PORT=29432 API_PORT=29080 REDIS_PORT=29379 podman compose -p campusrush-p2 --profile tools run --rm test

phase2-demo:
	podman exec campusrush-p2_api_1 python -m scripts.demo --host http://127.0.0.1:8000

.PHONY: standard-up standard-test burst-boundary redis-boundary
standard-up:
	$(PYTHON) -m scripts.standard_up

standard-test:
	.venv/bin/podman-compose -f compose.phase3.yaml -p campusrush-p3 --profile tools run --rm test

burst-boundary:
	$(PYTHON) -m scripts.phase3_bursts

redis-boundary:
	$(PYTHON) -m scripts.phase3_steady
