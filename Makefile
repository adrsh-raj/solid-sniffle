PYTHON ?= python3.11
VENV := workstation/.venv

.PHONY: workstation workstation-setup workstation-test
workstation: $(VENV)/.ready workstation/frontend/dist/index.html
	$(VENV)/bin/python -m uvicorn workstation.api:app --host 127.0.0.1 --port 8767

workstation-setup: $(VENV)/.ready workstation/frontend/dist/index.html

$(VENV)/.ready: workstation/requirements.txt
	$(PYTHON) -m venv $(VENV)
	$(VENV)/bin/pip install -r $<
	touch $@

workstation/frontend/dist/index.html: $(wildcard workstation/frontend/src/*) $(wildcard workstation/frontend/src/components/*) $(wildcard workstation/frontend/*.json) workstation/frontend/index.html
	cd workstation/frontend && npm ci --include=dev --bin-links=true --no-audit --no-fund && npm run build

workstation-test: $(VENV)/.ready
	$(VENV)/bin/python -m unittest discover -s workstation/tests -v
