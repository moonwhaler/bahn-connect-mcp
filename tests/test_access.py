"""Per-user tool permissions, quota and activity logging on /mcp (no network)."""

import pytest

from tests.conftest import bearer, call, connect, payload, rpc

pytestmark = pytest.mark.anyio

MODERN = "2026-07-28"


async def modern(client, token, method, params=None, id_=7):
    body = {
        "jsonrpc": "2.0",
        "id": id_,
        "method": method,
        "params": {
            **(params or {}),
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": MODERN,
                "io.modelcontextprotocol/clientCapabilities": {},
                "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"},
            },
        },
    }
    headers = {**bearer(token), "MCP-Protocol-Version": MODERN, "Mcp-Method": method}
    if method == "tools/call":
        headers["Mcp-Name"] = params["name"]
    return await client.post("/mcp", json=body, headers=headers)


async def test_tools_list_is_filtered_per_user(env):
    env.add_user("alice", tools=["find_station", "plan_trip"])
    tok = (await connect(env.public))["access_token"]
    names = {t["name"] for t in payload(await rpc(env.public, tok, "tools/list"))["result"]["tools"]}
    assert names == {"find_station", "plan_trip"}


async def test_tools_list_filtered_on_modern_protocol(env):
    env.add_user("alice", tools=["find_station"])
    tok = (await connect(env.public))["access_token"]
    resp = await modern(env.public, tok, "tools/list")
    assert resp.status_code == 200, resp.text
    names = {t["name"] for t in payload(resp)["result"]["tools"]}
    assert names == {"find_station"}
    denied = await modern(env.public, tok, "tools/call", {"name": "station_board", "arguments": {}})
    body = payload(denied)
    assert body.get("result", {}).get("isError") or "error" in body


async def test_forbidden_tool_is_denied_and_logged(env):
    env.add_user("alice", tools=["find_station"])
    tok = (await connect(env.public))["access_token"]
    resp = await rpc(env.public, tok, "tools/call", {"name": "station_board", "arguments": {}})
    result = payload(resp)["result"]
    assert result["isError"] and "don't have access" in result["content"][0]["text"]
    rows, _ = env.c.users.activity(kind="tool")
    assert rows[0]["status"] == "denied" and rows[0]["tool"] == "station_board"


async def test_allowed_tool_works_and_is_logged(env):
    alice = env.add_user("alice", tools=["find_station"])
    tok = (await connect(env.public))["access_token"]
    found = await call(env.public, tok, "find_station", query="Köln")
    assert found["stations"][0]["name"] == "Köln Hbf"
    rows, _ = env.c.users.activity(kind="tool")
    assert rows[0]["status"] == "ok" and rows[0]["summary"] == "1 stations"
    assert env.c.users.usage_today(alice.id) == 0


async def test_quota_blocks_before_searching(env):
    env.add_user("alice", quota=0)
    tok = (await connect(env.public))["access_token"]
    invalid = await call(env.public, tok, "plan_trip", origin="Köln", destination="Berlin", depart_at="tomorrow")
    assert "must be a local time" in invalid["error"]
    denied = await call(env.public, tok, "plan_trip", origin="Köln", destination="Berlin")
    assert "Daily limit reached" in denied["error"]
    assert not env.transitous.paths("plan")
    rows, _ = env.c.users.activity(kind="tool", status="quota")
    assert len(rows) == 1


def test_try_charge_is_atomic_and_bounded(settings):
    from bahn_connect.db import Database
    from bahn_connect.users import UserStore

    db = Database(settings.db_path)
    users = UserStore(db, default_quota=5)
    user = users.create("carol")
    results = [users.try_charge(user.id, 2)[0] for _ in range(4)]
    assert results == [True, True, False, False]
    assert users.usage_today(user.id) == 4
    assert users.try_charge(user.id, 1) == (True, 5, 5)
    db.close()
