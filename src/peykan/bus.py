import threading
import time
from typing import Any, Dict, List

import can

from .config import get_settings
from .models import Frame

# Held for the length of a request/response exchange by anything in this
# process that does one in the background (the OBD poller) and by the
# exchanges that can't tell another client's answers from their own: ISO-TP
# listens to everything on its response ID, so a poller's Mode 01 reply on
# 0x7E8 would be taken for the start of a VIN or UDS response.
request_lock = threading.RLock()


def make_bus(interface: str, channel: str) -> can.BusABC:
    kwargs: Dict[str, Any] = {}
    settings = get_settings()
    if interface == "elm327":
        # Constructed directly rather than through python-can's entry-point
        # registry, so it works from a source checkout that isn't installed.
        from .elm327 import Elm327Bus

        return Elm327Bus(
            channel,
            baudrate=settings.elm327_baudrate,
            protocol=settings.elm327_protocol,
        )
    bitrate = settings.can_bitrate
    if bitrate:
        kwargs["bitrate"] = bitrate
    # ThreadSafeBus provides thread-safe send; for reading, regular interface is fine
    try:
        return can.ThreadSafeBus(interface=interface, channel=channel, **kwargs)
    except Exception:
        # Fallback to standard Bus if ThreadSafeBus not available or fails
        return can.interface.Bus(interface=interface, channel=channel, **kwargs)


def read_frames(bus: can.BusABC, duration_s: float = 1.0) -> List[Frame]:
    end = time.time() + duration_s
    frames: List[Frame] = []
    while time.time() < end:
        msg = bus.recv(timeout=0.1)
        if msg:
            frames.append(
                Frame(
                    timestamp=msg.timestamp,
                    arbitration_id=msg.arbitration_id,
                    data=bytes(msg.data),
                )
            )
    return frames


def shutdown_bus(bus: can.BusABC) -> None:
    """Attempt to cleanly shutdown a python-can bus; swallow errors for mock buses."""
    shutdown_fn = getattr(bus, "shutdown", None)
    if callable(shutdown_fn):
        try:
            shutdown_fn()
        except Exception:
            pass
