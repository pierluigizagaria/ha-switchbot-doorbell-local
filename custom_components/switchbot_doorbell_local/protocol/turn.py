"""Cloudflare Realtime TURN relay for remote WebRTC.

When Home Assistant is reached from outside through a web-only tunnel (for
example Cloudflare Tunnel), WebRTC has no direct path for its UDP media. A TURN
relay fixes that without opening router ports: Home Assistant and the browser
or app each connect out to the relay.

Cloudflare hands out short-lived credentials for a TURN key; this module asks
for them, keeps them cached and renews them well before they expire. The key's
API token never leaves Home Assistant; only the short-lived username and
credential are sent to the camera's viewers.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

import aiohttp

_LOGGER = logging.getLogger(__name__)

API_URL = "https://rtc.live.cloudflare.com/v1/turn/keys/{key_id}/credentials/generate-ice-servers"
CREDENTIAL_TTL = 86400  # seconds; Cloudflare allows up to 48 h
REFRESH_BEFORE = 12 * 3600  # renew when less than this is left
RETRY_DELAY = 300
REQUEST_TIMEOUT = 15


class TurnAuthError(Exception):
    """The TURN key id or API token was refused."""


class TurnConnectError(Exception):
    """Cloudflare could not be reached or answered unexpectedly."""


@dataclass
class IceServer:
    urls: list[str]
    username: str | None = None
    credential: str | None = None


@dataclass
class _Cached:
    servers: list[IceServer] = field(default_factory=list)
    expires: float = 0.0


def parse_ice_servers(payload: object) -> list[IceServer]:
    """Turn Cloudflare's answer into a list of ICE servers.

    Accepts both the current list form and the older single-object form.
    """
    if not isinstance(payload, dict):
        raise TurnConnectError("unexpected answer")
    raw = payload.get("iceServers")
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        raise TurnConnectError("answer without iceServers")
    servers: list[IceServer] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        urls = item.get("urls")
        if isinstance(urls, str):
            urls = [urls]
        if not isinstance(urls, list):
            continue
        urls = [u for u in urls if isinstance(u, str) and u.startswith(("stun:", "turn:", "turns:"))]
        if not urls:
            continue
        username = item.get("username")
        credential = item.get("credential")
        servers.append(
            IceServer(
                urls=urls,
                username=username if isinstance(username, str) else None,
                credential=credential if isinstance(credential, str) else None,
            )
        )
    if not any(u.startswith(("turn:", "turns:")) and s.username and s.credential for s in servers for u in s.urls):
        raise TurnConnectError("answer without TURN credentials")
    return servers


async def fetch_ice_servers(
    session: aiohttp.ClientSession, key_id: str, api_token: str, ttl: int = CREDENTIAL_TTL
) -> list[IceServer]:
    """Ask Cloudflare for fresh TURN credentials."""
    url = API_URL.format(key_id=key_id.strip())
    try:
        async with session.post(
            url,
            json={"ttl": ttl},
            headers={"Authorization": f"Bearer {api_token.strip()}"},
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
        ) as resp:
            if resp.status in (400, 401, 403, 404):
                raise TurnAuthError(f"HTTP {resp.status}")
            if resp.status >= 300:
                raise TurnConnectError(f"HTTP {resp.status}")
            payload = await resp.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
        raise TurnConnectError(type(err).__name__) from err
    return parse_ice_servers(payload)


class CloudflareTurn:
    """Keep a fresh set of Cloudflare TURN credentials at hand."""

    def __init__(self, session: aiohttp.ClientSession, key_id: str, api_token: str) -> None:
        self._session = session
        self._key_id = key_id
        self._token = api_token
        self._cached = _Cached()
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run(), name="switchbot_doorbell_local turn")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self._cached = _Cached()

    def ice_servers(self) -> list[IceServer]:
        """Current servers, or nothing if the credentials are missing or expired."""
        if time.time() >= self._cached.expires:
            return []
        return list(self._cached.servers)

    async def _run(self) -> None:
        auth_warned = False
        while True:
            try:
                servers = await fetch_ice_servers(self._session, self._key_id, self._token)
            except TurnAuthError as err:
                if not auth_warned:
                    _LOGGER.warning("Cloudflare refused the TURN key (%s); remote WebRTC has no relay", err)
                    auth_warned = True
                await asyncio.sleep(RETRY_DELAY * 12)
                continue
            except TurnConnectError as err:
                _LOGGER.warning("Could not get TURN credentials from Cloudflare (%s); retrying", err)
                await asyncio.sleep(RETRY_DELAY)
                continue
            auth_warned = False
            self._cached = _Cached(servers, time.time() + CREDENTIAL_TTL - 60)
            _LOGGER.debug("TURN credentials renewed, valid for %d s", CREDENTIAL_TTL)
            await asyncio.sleep(CREDENTIAL_TTL - REFRESH_BEFORE)
