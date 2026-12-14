.PHONY: lint pretty doc html

SRC ?= src tests

lint:
	flake8 --select=F --per-file-ignores="**/__init__.py:F401" $(SRC)
	black --check $(SRC)

pretty:
	black $(SRC)

SPHINXBUILD ?= sphinx-build
SPHINXAPIDOC ?= sphinx-apidoc
DOCS_SOURCE = docs/source
DOCS_BUILD = docs/build/html
DOCS_API = $(DOCS_SOURCE)/api

doc:
	LC_ALL=C LANG=C FERMILINK_ROUTER_ONLY_IMPORT=1 $(SPHINXAPIDOC) -f -e -M --remove-old -o $(DOCS_API) src/fermilink src/fermilink/web/app.py src/fermilink/web/storage_helpers.py
	LC_ALL=C LANG=C FERMILINK_ROUTER_ONLY_IMPORT=1 $(SPHINXBUILD) -b html -d docs/build/doctrees $(DOCS_SOURCE) $(DOCS_BUILD)

html:
	python -c 'import os, pathlib, webbrowser, sys; index = pathlib.Path("docs/build/html/index.html").resolve(); sys.exit("Docs not built; run `make doc` first.") if not index.exists() else (print(f"Built docs: {index.as_uri()}"), webbrowser.open(index.as_uri()) if (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY") or sys.platform == "darwin" or os.name == "nt") else print("Headless terminal detected (no DISPLAY); serve locally via: python -m http.server -d docs/build/html 8080"))'
