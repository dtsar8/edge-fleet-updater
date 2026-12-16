.PHONY: test-contracts

## Validate docs/contracts examples against the JSON Schemas
## (needs: python3 + jsonschema — Debian/Ubuntu: apt install python3-jsonschema)
test-contracts:
	python3 tools/validate_contracts.py
