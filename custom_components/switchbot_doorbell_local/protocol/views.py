"""Track who requested video separately from incoming media and microphone use."""

from __future__ import annotations

from dataclasses import dataclass, field

ANSWER_WINDOW = 65.0  # Doorbell Companion automation's answer window
CALL_GRACE = 8.0  # allow WebRTC handoff between phones or a network change


def looks_like_ha_view(offer: str) -> bool:
    """Best-effort hint for this camera, never an identity or permission check.

    HA frontend 20261125.7 adds audio before video. Companion 1.0.22
    (Android/iOS) adds video first unless a data channel is requested.
    Reject unfamiliar layouts and don't retain the SDP or its credentials.
    """
    media = []
    for line in offer.splitlines():
        if line.startswith("m="):
            fields = line[2:].split()
            if len(fields) < 4 or fields[1] == "0":
                return False
            media.append(fields[0])
    return media == ["audio", "video"]


@dataclass
class ViewRequests:
    """Requests for one physical kit. Never persist phone, call or session IDs."""

    sessions: set[str] = field(default_factory=set)
    viewers: set[str] = field(default_factory=set)
    hls: bool = False
    listen_only: set[str] = field(default_factory=set)
    pending_ring: str | None = None
    ring_time: float = 0.0
    call: tuple[str, str] | None = None
    disconnected_at: float | None = None

    @property
    def active(self) -> bool:
        return bool(self.viewers) or self.hls or self.call is not None

    @property
    def preview_only(self) -> bool:
        """A prewarmed WebRTC session is never an answer, even after expiry."""
        return self.call is None and bool(self.sessions) and self.sessions <= self.listen_only

    def incoming(self, ring: str, now: float) -> None:
        if self.pending_ring != ring and self.call is None:
            # A second press may reuse the open preview. The bridge keeps
            # the original battery deadline even when the ring ID changes.
            self.pending_ring = ring
            self.ring_time = now

    def opened(self, session: str, now: float, auto_monitor: bool, *, ha_view: bool = False) -> None:
        if session in self.sessions:
            return
        self.sessions.add(session)
        self.disconnected_at = None
        # Every video session owns its own request. Track order is only a
        # hint for handling microphone packets on the shared backchannel.
        if auto_monitor:
            self.viewers.add(session)
        ringing = self.pending_ring is not None and now - self.ring_time < ANSWER_WINDOW
        if not ha_view and (ringing or self.call is not None):
            self.listen_only.add(session)

    def closed(self, session: str, now: float) -> None:
        if session not in self.sessions:
            return
        self.sessions.remove(session)
        self.viewers.discard(session)
        self.listen_only.discard(session)
        if self.call is not None and not self.sessions:
            self.disconnected_at = now

    def answered(self, ring: str, call: str, now: float) -> bool:
        if self.pending_ring != ring or now - self.ring_time >= ANSWER_WINDOW or self.call:
            return False
        self.pending_ring = None
        self.call = (ring, call)
        self.disconnected_at = None if self.sessions else now
        return True

    def ended(self, ring: str, call: str) -> bool:
        if self.call != (ring, call):
            return False
        self.call = None
        self.disconnected_at = None
        return True

    def expire(self, now: float) -> bool:
        if self.pending_ring and now - self.ring_time >= ANSWER_WINDOW:
            self.pending_ring = None
        if self.disconnected_at is None or now - self.disconnected_at < CALL_GRACE:
            return False
        self.call = None
        self.disconnected_at = None
        return True

    def reset(self) -> None:
        """Stop all requests at the battery limit. Old sessions cannot renew it."""
        self.viewers.clear()
        self.hls = False
        self.call = None
        self.pending_ring = None
        self.disconnected_at = None
