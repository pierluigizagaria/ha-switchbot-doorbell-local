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
"""

from __future__ import annotations

from collections.abc import Callable
import secrets

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

RESPONSE_UNLOCK = bytes([0x98, 0x08, 0x7F, 0x7F, 0x00])
RESPONSE_LOCK = bytes([0x90, 0x0A, 0x7F, 0x7F, 0x00])
STATE_TAIL = bytes([0x08, 0x08, 0x41, 0x00, 0x00, 0x00, 0x00, 0x80, 0xF2, 0xFB, 0x00, 0x00, 0x00])

KIND_IV = "iv"
KIND_UNLOCK = "unlock"
KIND_LOCK = "lock"
KIND_STATE = "state"
KIND_OTHER = "other"


def classify(plaintext: bytes) -> str:
    if plaintext[:2] == b"\x0f\x4e" and len(plaintext) >= 8:
        return KIND_LOCK if not any(plaintext[4:8]) else KIND_UNLOCK
    if plaintext[:3] == b"\x0f\x4f\x81":
        return KIND_STATE
    return KIND_OTHER


class LockEmulator:
    """Stateless apart from the session IV and the lock position."""

    def __init__(self, key: bytes, on_command: Callable[[str, bytes], None] | None = None) -> None:
        if len(key) != 16:
            raise ValueError("the shared key is 16 bytes")
        self._key = key
        self._on_command = on_command
        self._iv: bytes | None = None
        self.locked = True
        self.commands = 0

    def _ctr(self, data: bytes) -> bytes:
        assert self._iv is not None
        return Cipher(algorithms.AES(self._key), modes.CTR(self._iv)).encryptor().update(data)

    def handle(self, frame: bytes) -> bytes:
        """Return the notification answering ``frame``."""
        if len(frame) >= 8 and frame[0] == 0x57 and frame[1:4] == b"\0\0\0" and frame[4:6] == b"\x0f\x21":
            self._iv = secrets.token_bytes(16)
            self._notify(KIND_IV, frame[4:8])
            return b"\x01\x00\x00\x00" + self._iv
        if len(frame) < 4 or frame[0] != 0x57 or self._iv is None:
            self._notify(KIND_OTHER, frame)
            return b"\x01"
        header = bytes([0x01, frame[1], frame[2], frame[3]])
        plaintext = self._ctr(frame[4:])
        kind = classify(plaintext)
        self.commands += 1
        if kind == KIND_UNLOCK:
            self.locked = False
            reply = RESPONSE_UNLOCK
        elif kind == KIND_LOCK:
            self.locked = True
            reply = RESPONSE_LOCK
        elif kind == KIND_STATE:
            reply = bytes([0x81 if self.locked else 0x91]) + STATE_TAIL
        else:
            reply = b""
        self._notify(kind, plaintext)
        return header + (self._ctr(reply) if reply else b"")

    def _notify(self, kind: str, data: bytes) -> None:
        if self._on_command:
            self._on_command(kind, data)
