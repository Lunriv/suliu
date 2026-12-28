"""原件卷经平台实际 multipart 解析、受理、绑定和检索。测试只替代外部对象存储。"""

from hashlib import sha256
from json import loads
from uuid import uuid4

from fastapi.testclient import TestClient

from suliu import api
from suliu.config import FileSettings

from . import test_retrieval as retrieval
from .permissions import grant
from .test_files import encode, send
from .test_lineage import authorize, trace
from .test_retrieval import TEXT, access, call, source
from .test_service import service_app

db = retrieval.db


class MemoryObjects:
    transport_errors = ()

    def __init__(self, settings):
        self.binding = settings.binding
        self.contents = {}

    def verify_bucket(self):
        assert self.binding[1] == "private-bucket"

    def put(self, ref, volume):
        assert sha256(volume.data).hexdigest() == volume.digest
        self.contents[str(ref)] = volume.data
        return str(uuid4())

    def discard(self, ref):
        self.contents.pop(str(ref), None)


def test_backward_search_hits_link_original_file_without_body_or_storage_route(
    db, monkeypatch
):
    monkeypatch.setattr(api, "Originals", MemoryObjects)
    files = FileSettings(
        endpoint="local-adapter",
        bucket="private-bucket",
        access_key="unused",
        secret_key="unused",
    )
    with TestClient(
        service_app(db.settings.model_copy(update={"files": files}))
    ) as client:
        registered = source(client, {"v": TEXT}, ["search"])
        src = registered["source"]
        grant(
            client,
            "source",
            src,
            {"actions": ["submit", "submit_file"]},
            purpose="send",
        )
        manifest, parts = encode(
            [[{"v": "不命中"}], [{"v": "前项"}, {"v": "甲乙🌊河岸丙"}]]
        )
        batch = send(client, src, manifest, parts)
        ref = batch["submission"]
        grant(client, "submission", ref, access([["v"]]))
        authorize(client)
        item = {
            "role": "source",
            "ordinal": 0,
            "target": {"kind": "source_slice", "ref": ref},
        }
        body = {
            "inputs": [item],
            "kind": "search",
            "text": ["v"],
            "query": "河岸",
            "match": "substring",
            "chunks": {"size": 4, "overlap": 2},
        }
        result = call(client, "queries", body)
        (report,) = trace(client, result["deliveryRef"], "delivery")["items"]
        (hit,) = report["searchHits"]
        assert hit["unit"] == result["result"][0]["unit"] and hit["rank"] == 1
        assert hit["record"] == 2 and (hit["start"], hit["end"]) == (2, 6)
        (origin,) = hit["origins"]
        assert origin["submission"] == ref and origin["position"] == 2
        assert (
            origin["paths"] == [["v"]]
            and origin["volume"] == 1
            and origin["member"] == 1
        )
        group = loads(client.app.state.originals.contents[origin["representation"]])
        fragment = group[origin["member"]]["v"][hit["start"] : hit["end"]]
        assert fragment == result["result"][0]["text"] == "🌊河岸丙"
        assert all(
            t not in str(report) for t in ("河岸", "private-bucket", "local-adapter")
        )
        assert "searchHits" not in trace(client, ref)["items"][0]
        assert (
            "searchHits"
            not in trace(
                client, result["deliveryRef"], "delivery", granularity="query"
            )["items"][0]
        )
        no_hit = call(client, "queries", body | {"query": "未出现的字"})
        (none,) = trace(client, no_hit["deliveryRef"], "delivery")["items"]
        assert none["searchHits"] == []
