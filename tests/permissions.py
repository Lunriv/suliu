"""通过公开入口登记实际许可。只有身份和初始授予依据由测试环境提供。"""

from datetime import UTC, datetime, timedelta

from suliu.context import Identity
from suliu.model.registry import Domain

A = Domain("org", "A")
B = Domain("org", "B")


def identify(token):
    match token:
        case "admin":
            return Identity("org", "admin", "admin", role="issuer")
        case "owner" | "user" | "viewer":
            return Identity("org", token, token, role="member")
        case "agent" | "different":
            return Identity("org", "user", "bot", token, "member")
        case "other_org":
            return Identity("org2", "user", "user", role="member")
        case "wrong_role":
            return Identity("org", "user", "user", role="another")
        case "other_actor":
            return Identity("org", "user", "other", "agent", "member")


def authority(tx, ctx, old, new):
    if (
        ctx.identity == identify("admin")
        and ctx.domain in {"A", "B"}
        and ctx.purpose == "manage"
    ):
        return "verified-domain-authority"
    return None


def post(client, path, payload, domain=A, token="owner", status=200):
    response = client.post(
        "/api/v1/" + path,
        headers={"Authorization": "Bearer " + token},
        json={"domain": domain.key, "purpose": "register", "scope": ["definition"]}
        | payload,
    )
    assert response.status_code == status, response.text
    return response.json()


def grant(
    client,
    kind,
    ref,
    permissions,
    domain=A,
    *,
    token="user",
    purpose="use",
    by="admin",
    status=201,
    expired=False,
    binding=1,
):
    who = identify(token)
    now = datetime.now(UTC)
    target = {"kind": kind, "ref": ref}
    if kind == "source":
        target["binding"] = binding
    body = {
        "subject": who.subject,
        "actor": who.actor,
        "role": who.role,
        "delegation": who.delegation,
        "purpose": purpose,
        "target": target,
        "permissions": permissions,
        "validFrom": (now - timedelta(hours=2)).isoformat(),
        "validUntil": (now + timedelta(hours=-1 if expired else 1)).isoformat(),
    }
    return post(
        client,
        "grants",
        {"purpose": "manage", "expectedRevision": None, "grant": body},
        domain,
        token=by,
        status=status,
    )
