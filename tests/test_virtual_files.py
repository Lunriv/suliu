"""动态供应的续卷取原交付输入。主动领取和失效后的重领不会替换当时的证据。"""

from copy import deepcopy

import pytest
from starlette.responses import JSONResponse

from . import test_adoption as a
from . import test_files as files
from . import test_governance as g
from . import test_lineage as line
from . import test_releases as releases
from . import test_supply as supply
from . import test_virtual as v
from .test_calculations import post
from .test_service import get

base_db = a.base_db
db = a.db
file_app = files.file_app
api = files.api


def test_dynamic_supply_resume_after_switch(api, db, monkeypatch):
    binding, model, req, target, _, _ = v.start(api, db)
    before = deepcopy(req)
    before["outputs"] = [{"key": "port", "mode": "adopt", "adopt": target}]
    g.grant(
        api,
        "source",
        binding["source"],
        {"actions": ["submit", "submit_file"]},
        purpose="send",
    )
    loaded = files.send(
        api, binding["source"], *files.encode([[{"v": "先"}], [{"v": "后"}]])
    )
    original = loaded["submission"]
    original_grant = a.permit(
        api,
        original,
        target["dataset"],
        project=files.FIELDS,
        expression=files.FIELDS,
        describe=files.FIELDS,
        disclose=files.FIELDS,
        recipient="user",
    )
    before["inputs"][0]["target"]["ref"] = original
    (one,) = post(api, "evaluations", {"evaluation": before})["outputs"]
    x, opts = a.create(api, model, key="rule")
    rule = {"dataset": x, "requirement": opts["requirement"], "previous": None}
    v.authorize(api, db, rule, publish=True)
    req["inputs"][0]["target"] = {"kind": "dataset", "ref": target["dataset"]}
    content = v.choose(api, rule, req)["content"]
    g.grant(
        api,
        "dataset",
        x,
        {
            "actions": ["query_supply", "verify_delivery", "export"],
            "recipient": "owner",
            "supply": [
                {
                    "scopeKey": "main",
                    "port": "dataset",
                    "revision": model,
                    "fields": files.FIELDS,
                }
            ],
        },
        token="owner",
    )
    candidate = releases.prepare(api, x, content, supply=supply.WINDOW, virtual=True)
    releases.choose(api, candidate["manifest"]["release"])
    body = supply.request(api, x)
    first = files.request(api, body, token="owner")
    assert first["outputs"][0]["result"] == [{"x0": "先"}]
    ref = first["deliveryRef"]
    g.grant(
        api, "domain", None, {"actions": ["trace"]}, token="viewer", purpose="govern"
    )

    def check_position(position, *, confirmed, pending):
        scope = {"position": position, "path": ["v"]}
        history = line.trace(api, original, scope=scope)
        assert history["matched"] == 1
        assert history["provided"] == int(confirmed)
        assert history["unconfirmed"] == int(pending)
        assert history["notSent"] == int(not confirmed and not pending)
        (item,) = history["items"]
        assert item["deliveryRef"] == ref
        assert item["evidence"] == ("L0" if confirmed else None)
        assert item["file"]["scopeVolumes"] == [position]
        assert item["file"]["pending"] == ([position] if pending else [])
        sent = [position] if confirmed else []
        assert item["file"]["confirmed"] == sent
        assert item["supplyInputs"][0]["providedPositions"] == sent

    check_position(0, confirmed=True, pending=False)
    check_position(1, confirmed=False, pending=False)
    send_response = JSONResponse.__call__

    async def interrupt_volume(self, scope, receive, send):
        if self.headers.get("X-Delivery-Ref") != ref:
            return await send_response(self, scope, receive, send)
        await send(
            {"type": "http.response.start", "status": 200, "headers": self.raw_headers}
        )
        await send(
            {"type": "http.response.body", "body": self.body[:7], "more_body": True}
        )
        raise ConnectionError("incomplete volume")

    with monkeypatch.context() as patch:
        patch.setattr(JSONResponse, "__call__", interrupt_volume)
        with pytest.raises(ConnectionError, match="incomplete volume"):
            files.request(api, body, token="owner", resume=files.resume(ref, 1, 0))
    pending = get(api, "deliveries/" + ref, token="owner")
    assert pending["file"]["confirmed"] == [0] and pending["file"]["pending"] == [1]
    assert pending["providedMembers"] == 1
    assert pending["file"]["lastAttempt"]["observation"] == "body_unknown"
    check_position(0, confirmed=True, pending=False)
    check_position(1, confirmed=False, pending=True)
    target["previous"] = one["selection"]
    second, _ = v.source(api, binding, target["dataset"], ("A", "B"))
    before["inputs"][0]["target"]["ref"] = second
    post(api, "evaluations", {"evaluation": before})
    resumed = files.request(api, body, token="owner", resume=files.resume(ref, 1, 0))
    assert resumed["outputs"][0]["result"] == [{"x0": "后"}]
    assert resumed["deliveryRef"] == ref
    assert first["volume"]["documentSha256"] == resumed["volume"]["documentSha256"]
    fresh = files.request(api, body, token="owner")
    assert fresh["outputs"][0]["result"] == [{"x0": "A"}]
    assert fresh["deliveryRef"] != ref
    assert fresh["volume"]["documentSha256"] != resumed["volume"]["documentSha256"]
    assert (
        get(api, "deliveries/" + fresh["deliveryRef"], token="owner")["providedMembers"]
        == 1
    )
    final = get(api, "deliveries/" + ref, token="owner")
    # 原尝试仍可能交到外部。重领证实第 1 卷已发，不替原尝试核销。
    assert final["file"]["confirmed"] == [0, 1] and final["file"]["pending"] == [1]
    assert not final["file"]["missing"] and final["file"]["continuousMembers"] == 2
    assert final["providedMembers"] == 2
    check_position(0, confirmed=True, pending=False)
    check_position(1, confirmed=True, pending=True)
    g.change(api, original_grant, None)
    files.request(
        api, body, token="owner", resume=files.resume(ref, 1, 0, 1), status=404
    )
    assert get(api, "deliveries/" + ref, token="owner")["providedMembers"] == 2
