"""A SwitchBot lock as the monitor's Bluetooth chip sees it.

The monitor binds its unlock key to a lock address and a 16-byte key it shares
with that lock. When the key is pressed, the chip connects to the lock, asks for
an IV and sends AES-128-CTR commands. Answering them the way a SwitchBot lock
does lets the chip report a successful unlock, and tells us at once that the
key was pressed.

Frames (write to cba20002, answer by notification on cba20003):

    57 00 00 00 0f 21 03 <kid>         IV request -> 01 00 00 00 <IV 16>
    57 <kid> <iv0> <iv1> <ciphertext>  command    -> 01 <kid> <iv0> <iv1> <ciphertext>

Answers are those of switchbot-keypad-bridge, taken from a real lock.

The lock is reachable by anyone in Bluetooth range and the protocol has no
message authentication, so only the exact frames the monitor sends are
accepted: the command must name the session's key id and IV, the IV is
short-lived, and the decrypted frame must match a known command byte for byte
(the unlock's credential bytes excepted). Anything else is invalid; repeated
invalid frames lock the emulator out for a while.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
import secrets
import time

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

RESPONSE_UNLOCK = bytes([0x98, 0x08, 0x7F, 0x7F, 0x00])
RESPONSE_LOCK = bytes([0x90, 0x0A, 0x7F, 0x7F, 0x00])
STATE_TAIL = bytes([0x08, 0x08, 0x41, 0x00, 0x00, 0x00, 0x00, 0x80, 0xF2, 0xFB, 0x00, 0x00, 0x00])

# Seen from the monitor: unlock 0f4e0103 00 80 01 01, lock 0f4e0103 00000000,
# state 0f4f81 02.
UNLOCK_PREFIX = bytes.fromhex("0f4e0103")
UNLOCK_MARKER = 0x80
LOCK_FRAME = bytes.fromhex("0f4e010300000000")
STATE_PREFIX = bytes.fromhex("0f4f81")

IV_LIFETIME = 30.0
COMMANDS_PER_IV = 8
LOCKOUT_THRESHOLD = 3
LOCKOUT_WINDOW = 600.0
LOCKOUT_TIME = 300.0

KIND_IV = "iv"
KIND_UNLOCK = "unlock"
KIND_LOCK = "lock"
KIND_STATE = "state"
KIND_INVALID = "invalid"
KIND_LOCKOUT = "lockout"


def classify(plaintext: bytes) -> str:
    """Name a decrypted command; KIND_INVALID unless it is one the monitor sends."""
    if len(plaintext) == 8 and plaintext == LOCK_FRAME:
        return KIND_LOCK
    if len(plaintext) == 8 and plaintext[:4] == UNLOCK_PREFIX and plaintext[5] == UNLOCK_MARKER:
        return KIND_UNLOCK
    if len(plaintext) == 4 and plaintext[:3] == STATE_PREFIX:
        return KIND_STATE
    return KIND_INVALID


@dataclass(slots=True)
class _Session:
    iv: bytes
    kid: int
    started: float
    commands: int = 0


class LockEmulator:
    """Session IVs, the lock position, and the lockout."""

    def __init__(
        self,
        key: bytes,
        on_command: Callable[[str, bytes], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if len(key) != 16:
            raise ValueError("the shared key is 16 bytes")
        self._key = key
        self._on_command = on_command
        self._clock = clock
        self._sessions: deque[_Session] = deque(maxlen=2)
        self._invalid: deque[float] = deque()
        self._locked_out_until = 0.0
        self.locked = True
        self.commands = 0
        self.invalid_frames = 0
        self.lockouts = 0
        # Set when the last frame was rejected: the caller drops the link.
        self.last_rejected = False

    @property
    def locked_out(self) -> bool:
        return self._clock() < self._locked_out_until

    def _ctr(self, iv: bytes, data: bytes) -> bytes:
        return Cipher(algorithms.AES(self._key), modes.CTR(iv)).encryptor().update(data)

    def _reject(self, frame: bytes) -> bytes:
        now = self._clock()
        self.last_rejected = True
        self.invalid_frames += 1
        self._invalid.append(now)
        while self._invalid and now - self._invalid[0] > LOCKOUT_WINDOW:
            self._invalid.popleft()
        self._notify(KIND_INVALID, frame[:8])
        if len(self._invalid) >= LOCKOUT_THRESHOLD and not self.locked_out:
            self._locked_out_until = now + LOCKOUT_TIME
            self._sessions.clear()
            self._invalid.clear()
            self.lockouts += 1
            self._notify(KIND_LOCKOUT, b"")
        return b"\x01"

    def handle(self, frame: bytes) -> bytes:
        """Return the notification answering ``frame``."""
        self.last_rejected = False
        if self.locked_out:
            self.last_rejected = True
            return b"\x01"
        now = self._clock()
        if len(frame) == 8 and frame[:7] == bytes.fromhex("570000000f2103"):
            session = _Session(secrets.token_bytes(16), frame[7], now)
            self._sessions.append(session)
            self._notify(KIND_IV, frame[4:8])
            return b"\x01\x00\x00\x00" + session.iv
        if len(frame) < 5 or frame[0] != 0x57:
            return self._reject(frame)
        session = next(
            (
                s
                for s in reversed(self._sessions)
                if s.kid == frame[1]
                and s.iv[:2] == frame[2:4]
                and now - s.started <= IV_LIFETIME
                and s.commands < COMMANDS_PER_IV
            ),
            None,
        )
        if session is None:
            return self._reject(frame)
        session.commands += 1
        plaintext = self._ctr(session.iv, frame[4:])
        kind = classify(plaintext)
        if kind == KIND_INVALID:
            return self._reject(frame)
        self.commands += 1
        if kind == KIND_UNLOCK:
            self.locked = False
            reply = RESPONSE_UNLOCK
        elif kind == KIND_LOCK:
            self.locked = True
            reply = RESPONSE_LOCK
        else:
            reply = bytes([0x81 if self.locked else 0x91]) + STATE_TAIL
        self._notify(kind, plaintext)
        return bytes([0x01, frame[1], frame[2], frame[3]]) + self._ctr(session.iv, reply)

    def _notify(self, kind: str, data: bytes) -> None:
        if self._on_command:
            self._on_command(kind, data)
