"""Consumer-driven contract test for the analytics API.

Why this exists
---------------
The React dashboard is a separate deployable. Nothing stops a backend change
from renaming `clicks` to `click_count` and passing every backend test while
breaking production the moment the frontend is redeployed. A contract test is
the cheap version of the guarantee that this cannot happen.

Approach
--------
A full Pact broker setup (`pact-python` + a running broker + `can-i-deploy`
gates in CI) is the production-grade answer, and the wiring for it is described
below. What is implemented here is the *provider verification* half, expressed
against a JSON Schema pact stored in `contracts/analytics-v1.json`:

* the consumer (frontend) declares the fields it reads;
* this test asserts a real provider response satisfies that declaration;
* CI fails on any removal or type change of a consumed field.

To graduate to a broker-backed Pact:

    1. `poetry add --group dev pact-python`
    2. Generate the consumer pact in the frontend's Vitest suite
       (`@pact-foundation/pact`), publish it to the broker.
    3. Replace `_load_contract()` below with `Verifier(...).verify_with_broker(...)`
       and add a `pact-broker can-i-deploy` step to `.github/workflows/deploy.yml`.

The assertions themselves do not change -- only where the contract comes from.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

# The event-loop scope is set globally in pyproject.toml
# (`asyncio_default_test_loop_scope = "session"`), so no per-module mark
# is needed -- and a module-level mark would wrongly apply the asyncio
# marker to the synchronous tests in this file too.

CONTRACT_PATH = Path(__file__).resolve().parents[3] / "contracts" / "analytics-v1.json"


def _load_contract() -> dict[str, Any]:
    """Load the consumer-declared contract (Pact broker stand-in)."""
    with CONTRACT_PATH.open(encoding="utf-8") as handle:
        return dict(json.load(handle))


@pytest.mark.contract
@pytest.mark.integration
class TestAnalyticsContract:
    async def test_contract_file_is_present_and_valid(self) -> None:
        # `async` like every other test in this integration-marked class, so the
        # autouse reset fixture is always resolved by an async test.
        contract = _load_contract()
        assert contract["consumer"] == "urlshortener-frontend"
        assert contract["provider"] == "urlshortener-api"
        assert contract["schema"]["type"] == "object"

    async def test_empty_response_satisfies_the_contract(
        self, client: Any, admin_headers: dict[str, str]
    ) -> None:
        import jsonschema

        response = await client.get("/api/analytics", headers=admin_headers)

        assert response.status_code == 200
        jsonschema.validate(instance=response.json(), schema=_load_contract()["schema"])

    async def test_populated_response_satisfies_the_contract(
        self, client: Any, admin_headers: dict[str, str]
    ) -> None:
        import jsonschema

        created = await client.post(
            "/api/links",
            json={"long_url": "https://example.com/contract", "custom_alias": "contract"},
        )
        assert created.status_code == 201
        await client.get("/contract")

        response = await client.get("/api/analytics", headers=admin_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["items"], "the populated case must actually contain an item"
        jsonschema.validate(instance=body, schema=_load_contract()["schema"])

    async def test_every_consumed_field_is_present(
        self, client: Any, admin_headers: dict[str, str]
    ) -> None:
        """Explicit field-by-field check, so a failure names the missing field."""
        created = await client.post(
            "/api/links",
            json={"long_url": "https://example.com/fields", "custom_alias": "fields"},
        )
        assert created.status_code == 201
        await client.get("/fields")

        body = (await client.get("/api/analytics", headers=admin_headers)).json()
        contract = _load_contract()

        for field in contract["consumedFields"]["response"]:
            assert field in body, f"consumer reads '{field}' but the provider omitted it"

        item = body["items"][0]
        for field in contract["consumedFields"]["item"]:
            assert field in item, f"consumer reads item.'{field}' but the provider omitted it"

    async def test_auth_contract_is_honoured(self, client: Any) -> None:
        """The consumer relies on 401 (not 403) to prompt for the key again."""
        response = await client.get("/api/analytics")
        assert response.status_code == 401
        assert response.json()["code"] == _load_contract()["errorContract"]["unauthorizedCode"]
