"""TCP handshake a secondary monitor performs with the master (port 1600).

Frame layout (little endian)::

    0   u16  0xAF55
    2   u16  type        0 client hello, 1 server hello, 2 hello ack
    4   u32  payload length
    8   u64  UTC milliseconds
    16  16 B ASCII IV    (client hello only)
    32  6 B  client MAC
    48       payload: AES-128-CBC, PKCS#7

The key is the 16-character string the master hands out to secondaries
(see ``blekey``); the IV is chosen by the client.
"""

from __future__ import annotations

import asyncio
import secrets
import string
import struct
import time

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

HANDSHAKE_PORT = 1600
FRAME_MAGIC = 0xAF55
FRAME_HEADER = 0x30
TYPE_CLIENT_HELLO = 0
TYPE_SERVER_HELLO = 1
TYPE_HELLO_ACK = 2


class HandshakeError(Exception):
    """The master refused or did not answer the handshake."""


class WrongKeyError(HandshakeError):
    """The master answered, but not with a valid ``server hello`` (stale key)."""


def random_iv() -> bytes:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(16)).encode()


def encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    padder = padding.PKCS7(128).padder()
    data = padder.update(plaintext) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return enc.update(data) + enc.finalize()


def decrypt(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    raw = dec.update(ciphertext) + dec.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return unpadder.update(raw) + unpadder.finalize()


def build_frame(frame_type: int, payload: bytes, mac: bytes, iv: bytes | None) -> bytes:
    header = struct.pack("<HHIQ", FRAME_MAGIC, frame_type, len(payload), int(time.time() * 1000))
    header += (iv or b"\x00" * 16) + mac + b"\x00" * 10
    return header + payload


def parse_header(header: bytes) -> tuple[int, int, int]:
    magic, frame_type, length, _ts = struct.unpack_from("<HHIQ", header)
    return magic, frame_type, length


async def handshake(
    host: str,
    key: str,
    mac: bytes,
    *,
    port: int = HANDSHAKE_PORT,
    timeout: float = 5.0,
) -> bytes:
    """Run client hello / server hello / ack; raise on failure.

    Returns the IV: together with the key it also decrypts the keyframes the
    master sends to this secondary (AES-128-CBC, PKCS#7, IV reset per frame).
    """
    key_bytes = key.encode("latin-1")
    if len(key_bytes) != 16 or len(mac) != 6:
        raise ValueError("key must be 16 characters and mac 6 bytes")
    iv = random_iv()
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout
        )
    except (OSError, asyncio.TimeoutError) as err:
        raise HandshakeError(f"cannot reach {host}:{port}: {err}") from err
    try:
        writer.write(build_frame(TYPE_CLIENT_HELLO, encrypt(key_bytes, iv, b"client hello"), mac, iv))
        await writer.drain()
        try:
            header = await asyncio.wait_for(reader.readexactly(FRAME_HEADER), timeout)
            magic, frame_type, length = parse_header(header)
            if magic != FRAME_MAGIC or frame_type != TYPE_SERVER_HELLO or not 0 < length <= 64:
                raise WrongKeyError(f"unexpected reply type={frame_type} len={length}")
            body = await asyncio.wait_for(reader.readexactly(length), timeout)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError) as err:
            # the master drops the connection when the key does not match
            raise WrongKeyError("no server hello") from err
        try:
            reply = decrypt(key_bytes, iv, body)
        except ValueError as err:
            raise WrongKeyError("server hello does not decrypt") from err
        if reply != b"server hello":
            raise WrongKeyError("unexpected server hello payload")
        writer.write(build_frame(TYPE_HELLO_ACK, encrypt(key_bytes, iv, b"server hello ack"), mac, None))
        await writer.drain()
        return iv
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
