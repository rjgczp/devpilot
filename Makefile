.PHONY: verify

# Actual browser -> isolated Worker -> persisted history, never production.
verify:
	sh ./scripts/verify-isolated-demo.sh
