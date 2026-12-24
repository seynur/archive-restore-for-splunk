APP := archive_restore
VERSION := $(shell awk -F' *= *' '/^version/{print $$2; exit}' $(APP)/default/app.conf)
DIST := dist/$(APP)-$(VERSION).tgz
SPLUNK_SDK := 2.1.1

.PHONY: check test lint fmt package package-list appinspect bump release vendor clean

check: lint test

test:
	python3 -m pytest -q tests

lint:
	ruff check .
	ruff format --check .

fmt:
	ruff check --fix .
	ruff format .

# Re-vendor splunklib (pinned). deprecation dep is only used by splunklib.results (not imported).
vendor:
	rm -rf $(APP)/bin/lib && pip install --no-deps --target $(APP)/bin/lib splunk-sdk==$(SPLUNK_SDK)

# The app folder is exactly what ships; only caches and site config are left out.
TAR_EXCLUDES := --exclude='__pycache__' --exclude='*.pyc' --exclude='.*' \
  --exclude='$(APP)/local' --exclude='$(APP)/metadata/local.meta'

package: clean
	mkdir -p dist
	COPYFILE_DISABLE=1 tar $(TAR_EXCLUDES) -czf $(DIST) $(APP)
	@echo $(DIST)

# What the package would contain, without building it.
package-list:
	@COPYFILE_DISABLE=1 tar $(TAR_EXCLUDES) -cf - $(APP) | tar -tf -

appinspect: package
	splunk-appinspect inspect $(DIST) --mode precert

# Set the version in app.conf ([launcher], [id]) and app.manifest: make bump V=1.2.3
bump:
	@test -n "$(V)" || { echo "usage: make bump V=X.Y.Z" >&2; exit 2; }
	python3 scripts/bump_version.py $(V)

# Release gate before a Splunkbase upload: the package must come from a committed tree whose
# versions agree (app.conf [launcher] and [id], app.manifest; see tests/test_packaging.py).
release:
	@git diff --quiet && git diff --cached --quiet && test -z "$$(git status --porcelain)" \
	  || { echo "release: commit or stash your changes first" >&2; exit 1; }
	$(MAKE) check
	$(MAKE) appinspect
	@echo "ready to upload: $(DIST) (version $(VERSION))"

clean:
	rm -rf dist .pytest_cache
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
