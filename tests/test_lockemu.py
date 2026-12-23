from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from protocol.lockemu import (
    IV_LIFETIME,
    KIND_INVALID,
    KIND_IV,
    KIND_LOCK,
    KIND_LOCKOUT,
    KIND_STATE,
    KIND_UNLOCK,
    LOCKOUT_TIME,
    RESPONSE_LOCK,
    RESPONSE_UNLOCK,
    LockEmulator,
    classify,
)

KEY = bytes(range(16))
UNLOCK = bytes.fromhex("0f4e010300800101")
LOCK = bytes.fromhex("0f4e010300000000")
STATE = bytes.fromhex("0f4f8102")


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _ctr(iv: bytes, data: bytes) -> bytes:
    return Cipher(algorithms.AES(KEY), modes.CTR(iv)).encryptor().update(data)


def _emu(clock=None):
    seen = []
    emu = LockEmulator(KEY, lambda kind, pt: seen.append(kind), **({"clock": clock} if clock else {}))
    return emu, seen


def _session(emu: LockEmulator, kid: int = 0x15) -> bytes:
    reply = emu.handle(bytes.fromhex("570000000f2103") + bytes([kid]))
    assert reply[:4] == b"\x01\x00\x00\x00" and len(reply) == 20
    return reply[4:]


def _command(iv: bytes, plaintext: bytes, kid: int = 0x15) -> bytes:
    return bytes([0x57, kid]) + iv[:2] + _ctr(iv, plaintext)


def test_classify_accepts_only_the_monitors_frames():
    assert classify(LOCK) == KIND_LOCK
    assert classify(UNLOCK) == KIND_UNLOCK
    assert classify(bytes.fromhex("0f4e010304800a00")) == KIND_UNLOCK
    assert classify(STATE) == KIND_STATE
    # Close but not exact: rejected.
    assert classify(bytes.fromhex("0f4e010300810101")) == KIND_INVALID
    assert classify(bytes.fromhex("0f4e010200800101")) == KIND_INVALID
    assert classify(bytes.fromhex("0f4e0103008001")) == KIND_INVALID
    assert classify(bytes.fromhex("0f4e01030000000001")) == KIND_INVALID
    assert classify(bytes.fromhex("0f4f810200")) == KIND_INVALID
    assert classify(bytes.fromhex("0f6f")) == KIND_INVALID


def test_unlock_and_lock_answered_like_a_lock():
    emu, seen = _emu()
    iv = _session(emu)
    reply = emu.handle(_command(iv, UNLOCK))
    assert reply[:4] == bytes([0x01, 0x15]) + iv[:2]
    assert _ctr(iv, reply[4:]) == RESPONSE_UNLOCK
    assert emu.locked is False
    reply = emu.handle(_command(iv, LOCK))
    assert _ctr(iv, reply[4:]) == RESPONSE_LOCK and emu.locked is True
    assert seen == [KIND_IV, KIND_UNLOCK, KIND_LOCK]
    assert not emu.last_rejected


def test_state_poll_reports_position():
    emu, _ = _emu()
    iv = _session(emu)
    assert _ctr(iv, emu.handle(_command(iv, STATE))[4:])[0] == 0x81
    emu.locked = False
    assert _ctr(iv, emu.handle(_command(iv, STATE))[4:])[0] == 0x91


def test_command_must_name_the_session():
    emu, seen = _emu()
    iv = _session(emu)
    # No IV requested with that key id, or a header that is not the IV's.
    assert emu.handle(_command(iv, UNLOCK, kid=0x16)) == b"\x01" and emu.last_rejected
    bad = bytearray(_command(iv, UNLOCK))
    bad[2] ^= 0xFF
    assert emu.handle(bytes(bad)) == b"\x01" and emu.last_rejected
    assert KIND_UNLOCK not in seen


def test_command_before_iv_is_rejected():
    emu, seen = _emu()
    assert emu.handle(bytes.fromhex("5715aabb00112233")) == b"\x01"
    assert emu.last_rejected and seen == [KIND_INVALID]


def test_random_ciphertext_is_rejected():
    emu, seen = _emu()
    iv = _session(emu)
    emu.handle(bytes([0x57, 0x15]) + iv[:2] + bytes(8))
    assert emu.last_rejected and seen[-1] == KIND_INVALID


def test_iv_expires():
    clock = Clock()
    emu, seen = _emu(clock)
    iv = _session(emu)
    clock.now += IV_LIFETIME + 1
    emu.handle(_command(iv, UNLOCK))
    assert emu.last_rejected and KIND_UNLOCK not in seen


def test_repeated_invalid_frames_lock_out():
    clock = Clock()
    emu, seen = _emu(clock)
    for _ in range(3):
        emu.handle(bytes.fromhex("5715aabb00112233"))
    assert KIND_LOCKOUT in seen and emu.locked_out and emu.lockouts == 1
    # While locked out even the monitor's real frames are ignored.
    assert emu.handle(bytes.fromhex("570000000f210315")) == b"\x01"
    assert seen.count(KIND_IV) == 0
    clock.now += LOCKOUT_TIME + 1
    iv = _session(emu)
    emu.handle(_command(iv, UNLOCK))
    assert seen[-1] == KIND_UNLOCK
