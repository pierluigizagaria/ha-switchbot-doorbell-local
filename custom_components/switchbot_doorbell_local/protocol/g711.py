"""G.711 mu-law and 8 kHz <-> 16 kHz conversion (no numpy, no audioop)."""

from __future__ import annotations

from array import array
import sys

_BIAS = 0x84
_CLIP = 32635


def _encode_sample(sample: int) -> int:
    sign = 0x80 if sample < 0 else 0
    if sample < 0:
        sample = -sample
    sample = min(sample, _CLIP) + _BIAS
    exponent = 7
    mask = 0x4000
    while exponent > 0 and not sample & mask:
        exponent -= 1
        mask >>= 1
    mantissa = (sample >> (exponent + 3)) & 0x0F
    return ~(sign | (exponent << 4) | mantissa) & 0xFF


def _decode_sample(byte: int) -> int:
    byte = ~byte & 0xFF
    sign = byte & 0x80
    exponent = (byte >> 4) & 0x07
    mantissa = byte & 0x0F
    sample = (((mantissa << 3) + _BIAS) << exponent) - _BIAS
    return -sample if sign else sample


# 14-bit index (sample >> 2) is enough precision for mu-law.
_ENCODE = bytes(_encode_sample(((i ^ 0x2000) - 0x2000) << 2) for i in range(1 << 14))
_DECODE = array("h", (_decode_sample(b) for b in range(256)))


def _samples(pcm: bytes) -> array:
    a = array("h")
    a.frombytes(pcm[: len(pcm) & ~1])
    if sys.byteorder != "little":
        a.byteswap()
    return a


def _to_bytes(a: array) -> bytes:
    if sys.byteorder != "little":
        a = array("h", a)
        a.byteswap()
    return a.tobytes()


def pcm16_to_ulaw(pcm: bytes) -> bytes:
    """Little-endian 16-bit PCM -> mu-law, one byte per sample."""
    enc = _ENCODE
    return bytes(enc[(s >> 2) & 0x3FFF] for s in _samples(pcm))


def ulaw_to_pcm16(data: bytes) -> bytes:
    dec = _DECODE
    return _to_bytes(array("h", (dec[b] for b in data)))


def downsample_16k_to_8k(pcm: bytes) -> bytes:
    """Average sample pairs (simple low-pass + decimation)."""
    s = _samples(pcm)
    return _to_bytes(array("h", ((s[i] + s[i + 1]) >> 1 for i in range(0, len(s) - 1, 2))))


def upsample_8k_to_16k(pcm: bytes, last: int = 0) -> tuple[bytes, int]:
    """Linear interpolation; returns (pcm16k, last sample) for continuity."""
    s = _samples(pcm)
    out = array("h")
    prev = last
    for v in s:
        out.append((prev + v) >> 1)
        out.append(v)
        prev = v
    return _to_bytes(out), prev


def peak(pcm: bytes) -> int:
    s = _samples(pcm)
    return max((abs(v) for v in s), default=0)
