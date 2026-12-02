"""Background OBD-II Mode 01 polling, for adapters that can't listen passively.

A CAN interface hears every frame on the bus, so `LiveState` fills the
vehicle snapshot and dashboard on its own. An ELM327 only hears answers to
its own requests, so on one this thread asks for a handful of live PIDs in
a loop (as every OBD-II phone app does). The answers reach `LiveState`
through the adapter's shared connection and show up as `OBD:7E8` signals.

Every request goes through the transmit guard like any tool's; if the
policy refuses (read-only hardware), polling stops after saying why once.
"""
import logging
import threading
import time
from typing import List

import can

from ..bus import make_bus, request_lock, shutdown_bus
from ..config import Settings
from ..obd import DEFAULT_POLL_PIDS, build_request, wait_for_response
from ..parsing import parse_int
from ..safety import TransmitBlocked, TransmitGuard

logger = logging.getLogger(__name__)

PURPOSE = "obd_poll"


def poll_pids(settings: Settings) -> List[int]:
    """The PIDs to poll: the configured list, or by default the standard
    set on an ELM327 that may transmit and nothing anywhere else."""
    if settings.obd_poll_pids is not None:
        return [parse_int(p) for p in settings.obd_poll_pids]
    if settings.is_elm327 and settings.transmit_allowed:
        return list(DEFAULT_POLL_PIDS)
    return []


class ObdPoller(threading.Thread):
    def __init__(self, settings: Settings, guard: TransmitGuard, pids: List[int]):
        super().__init__(daemon=True, name="ObdPoller")
        self.settings = settings
        self.guard = guard
        self.pids = pids
        self.unsupported: set = set()
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        try:
            raw = make_bus(self.settings.can_interface, self.settings.can_channel)
        except Exception:
            logger.exception("OBD poller could not open the bus")
            return
        bus = self.guard.wrap(raw, PURPOSE)
        logger.info("Polling OBD-II PIDs %s", ", ".join(f"0x{p:02X}" for p in self.pids))
        misses = {pid: 0 for pid in self.pids}
        try:
            while not self._stop_event.is_set():
                started = time.monotonic()
                for pid in self.pids:
                    if pid in self.unsupported or self._stop_event.is_set():
                        continue
                    arb_id, data = build_request(0x01, pid)
                    request = can.Message(arbitration_id=arb_id, data=data, is_extended_id=False)
                    with request_lock:
                        try:
                            bus.send(request)
                        except TransmitBlocked as e:
                            logger.warning("OBD polling stopped: %s", e)
                            return
                        except can.CanError as e:
                            logger.warning("OBD poll of PID 0x%02X failed: %s", pid, e)
                            continue
                        answer = wait_for_response(bus, 0x01, 0.5, pid)
                    if answer is None:
                        # Not every car supports every PID; stop asking
                        # after a few silent tries rather than every second.
                        misses[pid] += 1
                        if misses[pid] >= 3:
                            self.unsupported.add(pid)
                            logger.info("PID 0x%02X: no answer, no longer polling it", pid)
                    else:
                        misses[pid] = 0
                elapsed = time.monotonic() - started
                self._stop_event.wait(max(0.0, self.settings.obd_poll_interval_s - elapsed))
        finally:
            shutdown_bus(raw)
