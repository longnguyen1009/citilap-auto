"""Synthetic transport-only test of the candidate internal lookup adapter."""
import json

import httpx

from app.connectors.managed_phone_lookup import ManagedLookupBinding, ManagedPhoneLookupAdapter

TOKEN = "fixture-lookup-only-token-000000000"
BINDING = ManagedLookupBinding("acc_zalo_777001", "connection_fixture", "777001", 17890, TOKEN)


def test_adapter_scope_exact_endpoint_and_minimal_response():
    calls = []

    def handle(request):
        calls.append(request)
        assert str(request.url) == "http://127.0.0.1:17890/api/v1/lookup/phone"
        assert request.method == "POST"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert json.loads(request.content) == {"uin": "777001", "phone": "0912345678"}
        return httpx.Response(200, json={"status": "FOUND", "uin": "777001", "uid": "9990001", "display_name": "Fixture"})

    adapter = ManagedPhoneLookupAdapter(lambda *_: BINDING, transport=httpx.MockTransport(handle))
    result = adapter.lookup("acc_zalo_777001", "connection_fixture", "777001", "+84912345678")
    assert result.status == "FOUND" and result.uid == "9990001"
    assert TOKEN not in repr(BINDING)
    for args in (("acc_zalo_777002", "connection_fixture", "777002"),
                 ("acc_zalo_777001", "wrong", "777001"), ("acc_zalo_777001", "connection_fixture", "777002")):
        assert adapter.lookup(*args, "0912345678").status == "OFFLINE"
    assert len(calls) == 1


def test_adapter_rejects_wrong_uin_extra_profile_redirect_and_distinguishes_statuses():
    for response, expected in (
        (httpx.Response(200, json={"status": "NOT_FOUND", "uin": "777001"}), "NOT_FOUND"),
        (httpx.Response(429), "RATE_LIMITED"),
        (httpx.Response(302, headers={"Location": "https://not-allowed.invalid"}), "OFFLINE"),
        (httpx.Response(200, json={"status": "FOUND", "uin": "777002", "uid": "1", "display_name": "Other"}), "OFFLINE"),
        (httpx.Response(200, json={"status": "FOUND", "uin": "777001", "uid": "1", "display_name": "A", "phone": "private"}), "OFFLINE"),
    ):
        calls = []
        def handle(request):
            calls.append(request)
            return response
        adapter = ManagedPhoneLookupAdapter(lambda *_: BINDING, transport=httpx.MockTransport(handle))
        assert adapter.lookup("acc_zalo_777001", "connection_fixture", "777001", "0912345678").status == expected
        assert len(calls) == 1
