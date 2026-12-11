"""Bluetooth input via bleak (Linux/BlueZ, Windows 10+, macOS)."""

from __future__ import annotations

import asyncio
import time

from .adparse import FHN_UUID


def make_callback(station):
    """bleak detection callback: pass Find Hub frames to the station."""
    def callback(device, adv):
        sd = adv.service_data or {}
        if any(str(k).lower() == FHN_UUID for k in sd):
            station.handle_service_data(device.address, adv.rssi, sd)
    return callback


async def run_scanner(station, stop: asyncio.Event, tick_every: float = 5.0,
                      on_tick=None, adapter: str | None = None) -> None:
    try:
        from bleak import BleakScanner
    except ImportError as e:  # pragma: no cover
        raise SystemExit("bleak is not installed: pip install -r requirements.txt") from e

    callback = make_callback(station)
    kwargs = {}
    if adapter:  # Linux only, e.g. "hci1"
        kwargs["bluez"] = {"adapter": adapter}
    scanner = BleakScanner(detection_callback=callback, scanning_mode="active", **kwargs)
    try:
        await scanner.start()
    except Exception as e:
        raise SystemExit(
            f"Could not start Bluetooth scanning ({type(e).__name__}: {e}).\n"
            "Linux: check the bluetooth service is running and the adapter is on "
            "(systemctl status bluetooth; bluetoothctl power on).\n"
            "Windows: check Bluetooth is switched on in Settings."
        ) from e
    try:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=tick_every)
            except asyncio.TimeoutError:
                pass
            station.tick(time.time())
            if on_tick:
                on_tick()
    finally:
        await scanner.stop()
