"""Small, dependency-free elliptic-curve arithmetic for the two curves used by
Google's Find Hub Network (formerly Find My Device Network) trackers.

Only scalar multiplication of the generator is needed (R = r * G), and only the
x coordinate of the result is used.  None of this is secret-key signing, so a
plain (non constant-time) implementation is fine for a receiver.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Curve:
    name: str
    p: int
    a: int
    b: int
    gx: int
    gy: int
    n: int
    size: int  # bytes of an x coordinate / advertised EID

    def contains(self, x: int, y: int) -> bool:
        return (y * y - (x * x * x + self.a * x + self.b)) % self.p == 0


SECP160R1 = Curve(
    name="secp160r1",
    p=0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF7FFFFFFF,
    a=0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF7FFFFFFC,
    b=0x1C97BEFC54BD7A8B65ACF89F81D4D4ADC565FA45,
    gx=0x4A96B5688EF573284664698968C38BB913CBFC82,
    gy=0x23A628553168947D59DCC912042351377AC5FB32,
    n=0x0100000000000000000001F4C8F927AED3CA752257,
    size=20,
)

SECP256R1 = Curve(
    name="secp256r1",
    p=0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF,
    a=0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFC,
    b=0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B,
    gx=0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
    gy=0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5,
    n=0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551,
    size=32,
)

CURVES = {c.name: c for c in (SECP160R1, SECP256R1)}
CURVE_BY_EID_LEN = {c.size: c for c in (SECP160R1, SECP256R1)}


# --- Jacobian-coordinate arithmetic (X, Y, Z) -> affine (X/Z^2, Y/Z^3) ---------

def _double(c: Curve, P):
    X, Y, Z = P
    if Y == 0 or Z == 0:
        return (0, 1, 0)
    p = c.p
    YY = Y * Y % p
    S = 4 * X * YY % p
    ZZ = Z * Z % p
    M = (3 * X * X + c.a * ZZ * ZZ) % p
    X3 = (M * M - 2 * S) % p
    Y3 = (M * (S - X3) - 8 * YY * YY) % p
    Z3 = 2 * Y * Z % p
    return (X3, Y3, Z3)


def _add(c: Curve, P, Q):
    if P[2] == 0:
        return Q
    if Q[2] == 0:
        return P
    p = c.p
    X1, Y1, Z1 = P
    X2, Y2, Z2 = Q
    Z1Z1 = Z1 * Z1 % p
    Z2Z2 = Z2 * Z2 % p
    U1 = X1 * Z2Z2 % p
    U2 = X2 * Z1Z1 % p
    S1 = Y1 * Z2 * Z2Z2 % p
    S2 = Y2 * Z1 * Z1Z1 % p
    if U1 == U2:
        if S1 != S2:
            return (0, 1, 0)
        return _double(c, P)
    H = (U2 - U1) % p
    R = (S2 - S1) % p
    HH = H * H % p
    HHH = H * HH % p
    V = U1 * HH % p
    X3 = (R * R - HHH - 2 * V) % p
    Y3 = (R * (V - X3) - S1 * HHH) % p
    Z3 = H * Z1 * Z2 % p
    return (X3, Y3, Z3)


def scalar_mult_g(c: Curve, k: int) -> tuple[int, int] | None:
    """Return affine (x, y) of k*G, or None for the point at infinity."""
    k %= c.n
    if k == 0:
        return None
    R = (0, 1, 0)
    P = (c.gx, c.gy, 1)
    for bit in bin(k)[2:]:
        R = _double(c, R)
        if bit == "1":
            R = _add(c, R, P)
    X, Y, Z = R
    if Z == 0:
        return None
    zinv = pow(Z, -1, c.p)
    zinv2 = zinv * zinv % c.p
    return (X * zinv2 % c.p, Y * zinv2 * zinv % c.p)
