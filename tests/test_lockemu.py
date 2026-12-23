from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from protocol.lockemu import (
    KIND_IV,
    KIND_STATE,
    KIND_UNLOCK,
    RESPONSE_UNLOCK,
    LockEmulator,
    classify,
)

KEY = bytes(range(16))


def _ctr(iv: bytes, data: bytes) -> bytes:
    return Cipher(algorithms.AES(KEY), modes.CTR(iv)).encryptor().update(data)


def _session(emu: LockEmulator) -> bytes:
    reply = emu.handle(bytes.fromhex("570000000f210315"))
    assert reply[:4] == b"\x01\x00\x00\x00" and len(reply) == 20
    return reply[4:]


def test_classify():
    assert classify(bytes.fromhex("0f4e010300000000")) == "lock"
    assert classify(bytes.fromhex("0f4e010304800a00")) == KIND_UNLOCK
    assert classify(bytes.fromhex("0f4f8107")) == KIND_STATE
    assert classify(bytes.fromhex("0f6f")) == "other"


def test_unlock_answered_like_a_lock():
    seen = []
    emu = LockEmulator(KEY, lambda kind, pt: seen.append((kind, pt)))
    iv = _session(emu)
    command = bytes.fromhex("0f4e010304800a00")
    reply = emu.handle(bytes([0x57, 0x15]) + iv[:2] + _ctr(iv, command))
    assert reply[:4] == bytes([0x01, 0x15]) + iv[:2]
    assert _ctr(iv, reply[4:]) == RESPONSE_UNLOCK
    assert seen == [(KIND_IV, bytes.fromhex("0f210315")), (KIND_UNLOCK, command)]
    assert emu.locked is False


def test_state_poll_reports_position():
    emu = LockEmulator(KEY)
    iv = _session(emu)
    reply = emu.handle(bytes([0x57, 0x15]) + iv[:2] + _ctr(iv, bytes.fromhex("0f4f8107")))
    assert _ctr(iv, reply[4:])[0] == 0x81
    emu.locked = False
    reply = emu.handle(bytes([0x57, 0x15]) + iv[:2] + _ctr(iv, bytes.fromhex("0f4f8107")))
    assert _ctr(iv, reply[4:])[0] == 0x91


def test_command_before_iv_is_acknowledged_only():
    assert LockEmulator(KEY).handle(bytes.fromhex("5715aabb00")) == b"\x01"
