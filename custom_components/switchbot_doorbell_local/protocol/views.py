"""Track who requested video separately from incoming media and microphone use."""

from __future__ import annotations

from dataclasses import dataclass, field

ANSWER_WINDOW = 65.0  # Doorbell Companion automation's answer window
PREVIEW_WINDOW = 30.0  # Android incoming-call UI timeout
CALL_GRACE = 8.0  # allow WebRTC handoff between phones or a network change


@dataclass
class ViewRequests:
    """Requests for one physical kit. Never persist phone, call or session IDs."""

    sessions: set[str] = field(default_factory=set)
    viewers: set[str] = field(default_factory=set)
    pending_ring: str | None = None
    ring_time: float = 0.0
    call: tuple[str, str] | None = None
    disconnected_at: float | None = None

    @property
    def active(self) -> bool:
        return bool(self.viewers) or self.call is not None

    def incoming(self, ring: str, now: float) -> None:
        if self.pending_ring != ring and self.call is None:
            self.pending_ring = ring
            self.ring_time = now

    def opened(self, session: str, now: float, auto_monitor: bool) -> None:
        if session in self.sessions:
            return
        self.sessions.add(session)
        self.disconnected_at = None
        preview = self.pending_ring is not None and now - self.ring_time < PREVIEW_WINDOW
        # A prewarmed connection stays a preview even after the ring times out.
        if auto_monitor and not preview and self.call is None:
            self.viewers.add(session)

    def closed(self, session: str, now: float) -> None:
        if session not in self.sessions:
            return
        self.sessions.remove(session)
        self.viewers.discard(session)
        if self.call is not None and not self.sessions:
            self.disconnected_at = now

    def answered(self, ring: str, call: str, now: float) -> bool:
        if self.pending_ring != ring or now - self.ring_time > ANSWER_WINDOW or self.call:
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
        if self.pending_ring and now - self.ring_time > ANSWER_WINDOW:
            self.pending_ring = None
        if self.disconnected_at is None or now - self.disconnected_at < CALL_GRACE:
            return False
        self.call = None
        self.disconnected_at = None
        return True

    def reset(self) -> None:
        """Stop all requests at the battery limit. Old sessions cannot renew it."""
        self.viewers.clear()
        self.call = None
        self.pending_ring = None
        self.disconnected_at = None
