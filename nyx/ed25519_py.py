"""Pure-Python Ed25519 (RFC 8032), used only when the `cryptography` package cannot load.

Some Windows machines block the compiled part of `cryptography` (for example
Smart App Control: "An Application Control policy has blocked this file").
This module produces exactly the same keys and signatures, so nodes using it
interoperate with nodes using `cryptography`. It is slower (a few milliseconds
per signature), which is fine for demos but not for benchmarks.
"""
import hashlib

p = 2 ** 255 - 19
q = 2 ** 252 + 27742317777372353535851937790883648493   # group order
d = -121665 * pow(121666, p - 2, p) % p
SQRT_M1 = pow(2, (p - 1) // 4, p)


def _sha512(b: bytes) -> bytes:
    return hashlib.sha512(b).digest()


def _inv(x):
    return pow(x, p - 2, p)


# points in extended coordinates (X, Y, Z, T), x = X/Z, y = Y/Z, x*y = T/Z
def _add(P, Q):
    A = (P[1] - P[0]) * (Q[1] - Q[0]) % p
    B = (P[1] + P[0]) * (Q[1] + Q[0]) % p
    C = 2 * P[3] * Q[3] * d % p
    D = 2 * P[2] * Q[2] % p
    E, F, G, H = B - A, D - C, D + C, B + A
    return (E * F % p, G * H % p, F * G % p, E * H % p)


def _double(P):
    A = P[0] * P[0] % p
    B = P[1] * P[1] % p
    C = 2 * P[2] * P[2] % p
    H = A + B
    E = H - (P[0] + P[1]) * (P[0] + P[1])
    G = A - B
    F = C + G
    return (E * F % p, G * H % p, F * G % p, E * H % p)


IDENT = (0, 1, 1, 0)
_gy = 4 * _inv(5) % p


def _recover_x(y, sign):
    if y >= p:
        return None
    x2 = (y * y - 1) * _inv(d * y * y + 1) % p
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (p + 3) // 8, p)
    if (x * x - x2) % p != 0:
        x = x * SQRT_M1 % p
    if (x * x - x2) % p != 0:
        return None
    if (x & 1) != sign:
        x = p - x
    return x


_gx = _recover_x(_gy, 0)
G = (_gx, _gy, 1, _gx * _gy % p)

# precomputed multiples 2^i * G make fixed-base multiplication (signing, keygen) fast
_G_POW = [G]
for _ in range(255):
    _G_POW.append(_double(_G_POW[-1]))


def _mul_base(s):
    R = IDENT
    i = 0
    while s:
        if s & 1:
            R = _add(R, _G_POW[i])
        s >>= 1
        i += 1
    return R


def _mul(s, P):
    R = IDENT
    while s:
        if s & 1:
            R = _add(R, P)
        P = _double(P)
        s >>= 1
    return R


def _equal(P, Q):
    return (P[0] * Q[2] - Q[0] * P[2]) % p == 0 and (P[1] * Q[2] - Q[1] * P[2]) % p == 0


def _compress(P):
    zi = _inv(P[2])
    x, y = P[0] * zi % p, P[1] * zi % p
    return int.to_bytes(y | ((x & 1) << 255), 32, "little")


def _decompress(b):
    if len(b) != 32:
        return None
    y = int.from_bytes(b, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, x * y % p)


def _expand(secret: bytes):
    h = _sha512(secret)
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


def public_key(secret: bytes) -> bytes:
    a, _ = _expand(secret)
    return _compress(_mul_base(a))


def sign(secret: bytes, msg: bytes) -> bytes:
    a, prefix = _expand(secret)
    A = _compress(_mul_base(a))
    r = int.from_bytes(_sha512(prefix + msg), "little") % q
    R = _compress(_mul_base(r))
    h = int.from_bytes(_sha512(R + A + msg), "little") % q
    s = (r + h * a) % q
    return R + int.to_bytes(s, 32, "little")


def verify(public: bytes, msg: bytes, signature: bytes) -> bool:
    if len(public) != 32 or len(signature) != 64:
        return False
    A = _decompress(public)
    R = _decompress(signature[:32])
    if A is None or R is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= q:
        return False
    h = int.from_bytes(_sha512(signature[:32] + public + msg), "little") % q
    return _equal(_mul_base(s), _add(R, _mul(h, A)))
