"""Cloudflare TURN credentials: parsing, the HTTP exchange and caching."""

import time

import aiohttp
import pytest
from aiohttp import web

from protocol import turn

ANSWER = {
    "iceServers": [
        {"urls": ["stun:stun.cloudflare.com:3478", "stun:stun.cloudflare.com:443"]},
        {
            "urls": [
                "turn:turn.cloudflare.com:3478?transport=udp",
                "turns:turn.cloudflare.com:443?transport=tcp",
                "https://not-an-ice-url",
            ],
            "username": "user",
            "credential": "pass",
        },
    ]
}


def test_parse_list_form():
    servers = turn.parse_ice_servers(ANSWER)
    assert servers[0].urls == ["stun:stun.cloudflare.com:3478", "stun:stun.cloudflare.com:443"]
    assert servers[0].username is None
    assert servers[1].urls == ["turn:turn.cloudflare.com:3478?transport=udp", "turns:turn.cloudflare.com:443?transport=tcp"]
    assert (servers[1].username, servers[1].credential) == ("user", "pass")


def test_parse_old_single_object_form():
    servers = turn.parse_ice_servers(
        {"iceServers": {"urls": ["turn:turn.cloudflare.com:3478"], "username": "u", "credential": "c"}}
    )
    assert len(servers) == 1 and servers[0].credential == "c"


@pytest.mark.parametrize(
    "payload",
    [None, [], {}, {"iceServers": "x"}, {"iceServers": [{"urls": ["stun:stun.cloudflare.com:3478"]}]}],
)
def test_parse_rejects_answers_without_turn(payload):
    with pytest.raises(turn.TurnConnectError):
        turn.parse_ice_servers(payload)


async def _server(handler):
    app = web.Application()
    app.router.add_post("/v1/turn/keys/{key}/credentials/generate-ice-servers", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}/v1/turn/keys/{{key_id}}/credentials/generate-ice-servers"


@pytest.mark.asyncio
async def test_fetch_sends_key_token_and_ttl(monkeypatch):
    seen = {}

    async def handler(request):
        seen["key"] = request.match_info["key"]
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = await request.json()
        return web.json_response(ANSWER, status=201)

    runner, url = await _server(handler)
    monkeypatch.setattr(turn, "API_URL", url)
    try:
        async with aiohttp.ClientSession() as session:
            servers = await turn.fetch_ice_servers(session, " key123 ", " k1secret ", ttl=60)
    finally:
        await runner.cleanup()
    assert seen == {"key": "key123", "auth": "Bearer k1secret", "body": {"ttl": 60}}
    assert servers[1].username == "user"


@pytest.mark.asyncio
@pytest.mark.parametrize("status,error", [(401, turn.TurnAuthError), (404, turn.TurnAuthError), (500, turn.TurnConnectError)])
async def test_fetch_errors(monkeypatch, status, error):
    async def handler(request):
        return web.Response(status=status)

    runner, url = await _server(handler)
    monkeypatch.setattr(turn, "API_URL", url)
    try:
        async with aiohttp.ClientSession() as session:
            with pytest.raises(error):
                await turn.fetch_ice_servers(session, "k", "t")
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_fetch_unreachable(monkeypatch):
    monkeypatch.setattr(turn, "API_URL", "http://127.0.0.1:1/{key_id}")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(turn.TurnConnectError):
            await turn.fetch_ice_servers(session, "k", "t")


@pytest.mark.asyncio
async def test_relay_caches_and_expires(monkeypatch):
    calls = []

    async def fake_fetch(session, key_id, token, ttl=turn.CREDENTIAL_TTL):
        calls.append((key_id, token))
        return turn.parse_ice_servers(ANSWER)

    monkeypatch.setattr(turn, "fetch_ice_servers", fake_fetch)
    relay = turn.CloudflareTurn(None, "key", "token")
    assert relay.ice_servers() == []
    relay.start()
    for _ in range(50):
        if relay.ice_servers():
            break
        await __import__("asyncio").sleep(0.01)
    assert calls == [("key", "token")]
    assert relay.ice_servers()[1].credential == "pass"
    # Past its lifetime the cached credential is no longer offered.
    now = time.time()
    monkeypatch.setattr(turn.time, "time", lambda: now + turn.CREDENTIAL_TTL)
    assert relay.ice_servers() == []
    await relay.stop()
    assert relay.ice_servers() == []
