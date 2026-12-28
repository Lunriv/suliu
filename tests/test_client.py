"""公开 Python 客户端只固定传输和上下文，范围与授权由平台决定。"""

from email.message import Message
from unittest.mock import patch

import pytest

from suliu.client import Client, SuliuError

from . import test_files as files
from .test_postgres import running_server
from .test_service import service_app

base_db, db, file_app, api = files.base_db, files.db, files.file_app, files.api


@pytest.mark.parametrize(
    "url",
    [
        "http://remote.invalid",
        "https://host/?token=x",
        "https://user@host",
        "ftp://host/",
        "https://host/api#fragment",
        "not-an-address",
    ],
)
def test_host_binds_service_address(url):
    with pytest.raises(ValueError, match="invalid_service_url"):
        Client(url, "actor", "domain", "purpose")


def test_single_context_and_static_contract_only():
    client = Client("https://service.invalid/prefix", "user", "A", "read")
    document = {
        "paths": {
            "/api/v1/datasets/{id}/revisions/{rev}": {
                "get": {"operationId": "readDatasetRevision"}
            },
            "/api/v1/catalog": {"get": {"operationId": "listCatalog"}},
            "/api/v1/queries": {"post": {"operationId": "query"}},
            "/api/v1/deliveries": {"post": {"operationId": "downloadFile"}},
            "/other": {"get": {"operationId": "unknown"}},
        }
    }
    with patch.object(
        client,
        "_request",
        side_effect=[
            document,
            {"items": [1], "nextCursor": "p2"},
            {"items": [2], "nextCursor": None},
            {},
            {},
        ],
    ) as transport:
        assert list(client.catalog(kind="content", limit=1)) == [1, 2]
        assert transport.call_args.kwargs["params"] == {
            "domain": "A",
            "purpose": "read",
            "scope": ["batch"],
            "kind": "content",
            "cursor": "p2",
            "limit": 1,
        }
        client.call("readDatasetRevision", path={"rev": "r1", "id": "a b"})
        assert transport.call_args.args == (
            "GET",
            "/api/v1/datasets/a%20b/revisions/r1",
        )
        client.call("query", body={"inputs": []})
        assert transport.call_count == 5
        for wrong in [{"domain": "B"}, {"purpose": "write"}, {"scope": ["other"]}]:
            with pytest.raises(ValueError, match="context_mismatch"):
                client.call("query", body=wrong)
            with pytest.raises(ValueError, match="context_mismatch"):
                client.call("downloadFile", body={"query": wrong})
        with pytest.raises(SuliuError, match="operation_unavailable"):
            client.call("unknown")
        with pytest.raises(ValueError, match="invalid_path_segment"):
            client.call("readDatasetRevision", path={"id": "../other", "rev": "r1"})
        assert transport.call_count == 5


def test_incomplete_or_corrupt_response_keeps_receipt_without_resending():
    client = Client("https://service.invalid", "user", "A", "use")
    client.contract = {
        "paths": {"/api/v1/deliveries": {"post": {"operationId": "downloadFile"}}}
    }
    with patch("suliu.client.HTTPSConnection") as connection:
        transport = connection.return_value
        response = transport.getresponse.return_value
        headers = Message()
        headers["Content-Type"] = "application/json"
        headers["X-Volume-SHA256"] = "0" * 64
        headers["X-Delivery-Ref"] = "original"
        response.status = 200
        response.headers = headers
        response.getheader.side_effect = headers.get
        response.read.side_effect = [b'{"volume": 1}', ConnectionResetError()]
        for sequence, reason in enumerate(["volume_mismatch", "transport_error"], 1):
            with pytest.raises(SuliuError, match=reason) as rejected:
                client.call("downloadFile", body={"query": {}})
            assert rejected.value.delivery_ref == "original"
            assert transport.request.call_count == sequence


def test_same_query_inline_and_over_real_file_volumes(api, db):
    submission, _ = files.upload(api, db)
    with running_server(db.settings, service_app, prefix="/service") as live:
        client = Client(str(live.base_url), "user", "A", "use")
        ref = submission["submission"]
        (entry,) = client.capabilities(target=ref, operation="query")["operations"]
        query = {
            "inputs": entry["inputs"],
            "projection": [{"key": "raw", "path": entry["fields"]["project"][0]}],
        }
        inline = client.call("query", body=query)
        op = next(
            x["operationId"]
            for x in entry["bindings"]
            if x["operationId"] == "downloadFile"
        )
        body = {
            "query": query,
            "mediaType": "application/json",
            "volumeMembers": 2,
        }
        with patch("suliu.client.sha256", wraps=files.sha256) as digest:
            page = client.call(op, body=body)
            ref = page["deliveryRef"]
            assert page["volume"]["volumeCount"] == 2
            resume = client.call(
                "verifyDelivery", path={"id": ref}, params={"view": "resume"}
            )
            assert resume == {"deliveryRef": ref, "confirmed": [0]}
            more = client.call(op, body=body | {"resume": resume | {"number": 1}})
            assert digest.call_count == 2
        assert more["deliveryRef"] == ref
        assert ref != inline["deliveryRef"]
        assert (
            page["result"] + more["result"]
            == inline["result"]
            == [{"raw": k} for k in "甲乙丙"]
        )
        proof = client.call("verifyDelivery", path={"id": ref})
        assert proof["file"]["confirmed"] == [0, 1] and proof["evidence"] == "L0"
