.DEFAULT_GOAL := help

PROJECT_DIR := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
export ACCOUNT FROM TO DETACH_ROOT CHAT
RUN = /bin/bash "$(PROJECT_DIR)/scripts/multicodex.sh"

.PHONY: help status launch setup setup-shared sync preview chats sync-chat migrate migrate-preview

help:
	@$(RUN) help

status:
	@$(RUN) status

launch setup setup-shared:
	@$(RUN) $@ --account "$$ACCOUNT"

sync preview:
	@$(RUN) $@ --from-account "$$FROM" --to-account "$$TO"

chats:
	@$(RUN) chats --account "$$ACCOUNT"

sync-chat:
	@$(RUN) sync-chat --from-account "$$FROM" --to-account "$$TO" --chat "$$CHAT"

migrate migrate-preview:
	@$(RUN) $@ --account "$$ACCOUNT" --detach-root "$$DETACH_ROOT"
