"""Rough distance from signal strength.

RSSI is a poor ruler: bodies, walls, pockets and the PC's antenna easily move
it by 10 dB, which is a factor of ~2.5 in distance.  Treat the numbers as
"very close / in the room / nearby / edge of range", not metres you can trust.
"""

from __future__ import annotations

# RSSI a typical 0 dBm tag gives at 1 m; tune with `--rssi-at-1m`.
DEFAULT_RSSI_AT_1M = -60.0
# Path-loss exponent: 2 in open air, 2.5-3.5 indoors.
DEFAULT_PATH_LOSS = 2.7


def estimate_distance(rssi: float, rssi_at_1m: float = DEFAULT_RSSI_AT_1M,
                      n: float = DEFAULT_PATH_LOSS) -> float:
    return round(10 ** ((rssi_at_1m - rssi) / (10 * n)), 1)


def proximity_label(rssi: float, rssi_at_1m: float = DEFAULT_RSSI_AT_1M) -> str:
    d = rssi_at_1m - rssi
    if d < 6:
        return "very close"
    if d < 18:
        return "in the room"
    if d < 30:
        return "nearby"
    return "edge of range"


class Smoother:
    """Exponential moving average; one value per key."""

    def __init__(self, alpha: float = 0.3):
        self.alpha = alpha
        self.values: dict[str, float] = {}

    def update(self, key: str, value: float) -> float:
        old = self.values.get(key)
        new = value if old is None else old + self.alpha * (value - old)
        self.values[key] = new
        return new

    def reset(self, key: str) -> None:
        self.values.pop(key, None)
