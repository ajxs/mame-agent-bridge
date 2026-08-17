# agentbridge - install and test
#
#   make install      symlink the plugin into MAME and the skill into ~/.claude
#   make install-copy same, but copy instead of symlink
#   make uninstall    remove both
#   make test         run the test suites
#
# Override paths as needed:
#   make install MAME=/opt/mame
# 
# To override the MAME binary used for testing, set MAME_BIN:
#   make check MAME_BIN=/path/to/mame_subtarget

.DELETE_ON_ERROR:
MAKEFLAGS += --warn-undefined-variables
MAKEFLAGS += --no-builtin-rules

MAME    ?= $(HOME)/src/mame
SKILLS  ?= $(HOME)/.claude/skills
HERE    := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))

PLUGIN_DEST := $(MAME)/plugins/agentbridge
SKILL_DEST  := $(SKILLS)/mame-re

LUA    ?= lua
PYTHON ?= python3

MAME_BIN ?= $(firstword $(wildcard $(MAME)/mame) $(shell command -v mame 2>/dev/null))

.PHONY: install install-copy uninstall test test-plugin test-mcp test-symbols check

install:
	@test -d "$(MAME)/plugins" || { echo "no such directory: $(MAME)/plugins (set MAME=...)"; exit 1; }
	@rm -rf "$(PLUGIN_DEST)" "$(SKILL_DEST)"
	@mkdir -p "$(SKILLS)"
	ln -s "$(HERE)" "$(PLUGIN_DEST)"
	ln -s "$(HERE)/skill" "$(SKILL_DEST)"
	@echo "linked $(PLUGIN_DEST) and $(SKILL_DEST)"
	@$(MAKE) --no-print-directory check

# Some tools do not follow symlinked directories when discovering content.
# If the skill is not picked up after `make install`, use this instead and
# re-run it after pulling changes.
install-copy:
	@test -d "$(MAME)/plugins" || { echo "no such directory: $(MAME)/plugins (set MAME=...)"; exit 1; }
	@rm -rf "$(PLUGIN_DEST)" "$(SKILL_DEST)"
	@mkdir -p "$(PLUGIN_DEST)" "$(SKILL_DEST)"
	cp -a plugin.json init.lua README.md mcp test "$(PLUGIN_DEST)"/
	cp -a skill/. "$(SKILL_DEST)"/
	@echo "copied to $(PLUGIN_DEST) and $(SKILL_DEST)"
	@$(MAKE) --no-print-directory check

uninstall:
	rm -rf "$(PLUGIN_DEST)" "$(SKILL_DEST)"
	@echo "removed $(PLUGIN_DEST) and $(SKILL_DEST)"

# Confirm MAME actually discovers the plugin, rather than assuming it did.
check:
	@if [ -n "$(MAME_BIN)" ] && [ -x "$(MAME_BIN)" ]; then \
		tmp=$$(mktemp -d); \
		( cd $$tmp && "$(MAME_BIN)" \
			-createconfig -pluginspath "$(MAME)/plugins" >/dev/null 2>&1 || true ); \
		if grep -q '^agentbridge' $$tmp/plugin.ini 2>/dev/null; then \
			echo "check: MAME discovers 'agentbridge'"; \
		else \
			echo "check: WARNING - MAME did not list 'agentbridge'"; \
		fi; \
		rm -rf $$tmp; \
	else \
		echo "check: skipped (no mame binary found)"; \
	fi

test: test-plugin test-mcp test-symbols

# Needs MAME's bundled dkjson; the harness finds it via MAME_PLUGINS or by
# looking relative to itself.
test-plugin:
	@MAME_PLUGINS="$(MAME)/plugins" $(LUA) test/test_plugin.lua

test-mcp:
	@port=8$$(( ($$$$ % 900) + 50 )); \
	$(PYTHON) test/fake_bridge.py $$port >/dev/null 2>&1 & \
	fake=$$!; sleep 1; \
	$(PYTHON) test/test_mcp.py $$port; rc=$$?; \
	kill $$fake 2>/dev/null; exit $$rc

test-symbols:
	@$(PYTHON) test/test_symbols.py
