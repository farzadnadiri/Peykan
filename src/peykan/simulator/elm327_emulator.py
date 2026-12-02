"""An ELM327 emulator in front of the simulated vehicle.

Speaks the ELM327 command set over TCP, like a Wi-Fi OBD-II dongle, and
turns each request into a CAN frame on a virtual bus where the simulator's
ECUs answer. Point Peykan at it with `PEYKAN_CAN_INTERFACE=elm327` and
`PEYKAN_CAN_CHANNEL=socket://127.0.0.1:35000` to exercise the whole ELM327
path (serial protocol, headers, receive filters, flow control) without a
dongle or a car: `peykan elm327 emulate`.

It implements the subset of the command set Peykan and common OBD apps
use; the behaviour follows the ELM327 data sheet (v2.x), but real clones
vary, so this is a development aid, not a reference implementation.
"""
from __future__ import annotations

import logging
import socketserver
import threading
import time
from typing import List, Optional, Tuple

import can

from ..elm327 import CAN_PROTOCOLS, receive_address

logger = logging.getLogger(__name__)

VERSION = "ELM327 v1.5"
DEFAULT_PORT = 35000
FIRST_RESPONSE_WAIT_S = 0.3  # like the adapter's default ATST (~200 ms) plus slack
NEXT_RESPONSE_WAIT_S = 0.1


class Elm327Emulator:
    """Command interpreter for one client connection."""

    def __init__(self, bus: can.BusABC, battery_v: float = 12.6):
        self.bus = bus
        self.battery_v = battery_v
        self.reset()

    def reset(self) -> None:
        self.echo = True
        self.linefeeds = False
        self.spaces = True
        self.headers = False
        self.auto_format = True
        self.flow_control = True
        self.protocol = "0"  # 0 = automatic, not yet detected
        self.auto = True
        self.header: Optional[int] = None
        self.priority = 0x18
        self.receive_filter: Optional[str] = None

    # --- command dispatch ------------------------------------------------
    def handle(self, line: str) -> str:
        """The adapter's full output for one command line, prompt included."""
        cmd = line.strip().upper().replace(" ", "")
        out: List[str] = []
        if self.echo:
            out.append(line.strip())
        if cmd:
            out.extend(self._at(cmd[2:]) if cmd.startswith("AT") else self._data(cmd))
        eol = "\r\n" if self.linefeeds else "\r"
        return eol.join(out) + eol + eol + ">"

    def _at(self, cmd: str) -> List[str]:
        flags = {"E": "echo", "L": "linefeeds", "S": "spaces", "H": "headers",
                 "CAF": "auto_format", "CFC": "flow_control"}
        for prefix, attr in flags.items():
            if cmd in (prefix + "0", prefix + "1"):
                setattr(self, attr, cmd.endswith("1"))
                return ["OK"]
        if cmd in ("Z", "WS"):
            self.reset()
            return ["", VERSION]
        if cmd == "I":
            return [VERSION]
        if cmd == "@1":
            return ["Peykan ELM327 emulator"]
        if cmd == "RV":
            return [f"{self.battery_v:.1f}V"]
        if cmd in ("D", "M0", "M1") or cmd.startswith(("AT", "ST", "AL", "NL")):
            if cmd == "D":
                self.reset()
            return ["OK"]
        if cmd.startswith(("SP", "TP")):
            number = cmd[2:].lstrip("A") or "0"
            if number != "0" and number not in CAN_PROTOCOLS:
                return ["?"]  # only CAN protocols exist on this "vehicle"
            self.protocol = number
            self.auto = number == "0"
            return ["OK"]
        if cmd == "DPN":
            return [("A" if self.auto else "") + self.protocol]
        if cmd == "DP":
            name = CAN_PROTOCOLS.get(self.protocol, ("", False))[0]
            return ["AUTO" + (", " + name if name else "")] if self.auto else [name]
        if cmd.startswith("SH") and len(cmd) in (5, 8, 10):
            value = int(cmd[2:], 16)
            if len(cmd) == 10:  # 4-byte form sets the priority bits too
                self.priority = value >> 24 & 0x1F
                value &= 0xFFFFFF
            self.header = value
            return ["OK"]
        if cmd.startswith("CP") and len(cmd) == 4:
            self.priority = int(cmd[2:], 16) & 0x1F
            return ["OK"]
        if cmd.startswith("CRA"):
            self.receive_filter = cmd[3:] or None
            return ["OK"]
        if cmd == "AR":
            self.receive_filter = None
            return ["OK"]
        return ["?"]

    @property
    def _extended(self) -> bool:
        return CAN_PROTOCOLS.get(self.protocol, ("", False))[1]

    # --- data requests ---------------------------------------------------------
    def _data(self, cmd: str) -> List[str]:
        if len(cmd) % 2 or len(cmd) > 16 or any(c not in "0123456789ABCDEF" for c in cmd):
            return ["?"]
        out: List[str] = []
        if self.protocol == "0":
            out.append("SEARCHING...")
            self.protocol = "6"  # the simulated vehicle: 11-bit, 500 kbaud
        payload = bytes.fromhex(cmd)
        if self.auto_format:
            if len(payload) > 7:
                return ["?"]
            payload = bytes([len(payload)]) + payload + bytes(7 - len(payload))
        extended = self._extended
        if self.header is None:
            arbitration_id = 0x18DB33F1 if extended else 0x7DF
        elif extended:
            arbitration_id = self.priority << 24 | self.header
        else:
            arbitration_id = self.header & 0x7FF
        self.bus.send(
            can.Message(arbitration_id=arbitration_id, data=payload, is_extended_id=extended)
        )
        responses = self._collect(arbitration_id, extended)
        if not responses:
            return out + ["NO DATA"]
        return out + [self._format(arb, data, extended) for arb, data in responses]

    def _accepts(self, arbitration_id: int, extended: bool, request_id: int) -> bool:
        pattern = self.receive_filter or receive_address(request_id, extended)
        if pattern is None:
            pattern = "XXXXXXXX" if extended else "7EX"
        text = f"{arbitration_id:08X}" if extended else f"{arbitration_id:03X}"
        if len(pattern) != len(text):
            return False
        return all(p == "X" or p == t for p, t in zip(pattern, text))

    def _collect(self, request_id: int, extended: bool) -> List[Tuple[int, bytes]]:
        responses: List[Tuple[int, bytes]] = []
        deadline = time.monotonic() + FIRST_RESPONSE_WAIT_S
        while (remaining := deadline - time.monotonic()) > 0:
            msg = self.bus.recv(timeout=remaining)
            if msg is None or bool(msg.is_extended_id) != extended:
                continue
            if not self._accepts(msg.arbitration_id, extended, request_id):
                continue
            data = bytes(msg.data)
            responses.append((msg.arbitration_id, data))
            deadline = max(deadline, time.monotonic() + NEXT_RESPONSE_WAIT_S)
            if self.flow_control and data and data[0] >> 4 == 0x1:
                self.bus.send(
                    can.Message(
                        arbitration_id=_flow_control_id(msg.arbitration_id, extended),
                        data=[0x30, 0x00, 0x00, 0, 0, 0, 0, 0],
                        is_extended_id=extended,
                    )
                )
        return responses

    def _format(self, arbitration_id: int, data: bytes, extended: bool) -> str:
        if not self.auto_format or self.headers:
            body = list(data)
        else:  # formatted, headers off: drop the PCI byte of single frames
            body = list(data[1:1 + data[0]]) if data and data[0] <= 7 else list(data)
        parts = [f"{b:02X}" for b in body]
        if self.headers:
            header = (
                [f"{arbitration_id >> s & 0xFF:02X}" for s in (24, 16, 8, 0)]
                if extended
                else [f"{arbitration_id:03X}"]
            )
            parts = header + parts
        return (" " if self.spaces else "").join(parts)


def _flow_control_id(response_id: int, extended: bool) -> int:
    if not extended:
        return response_id - 8
    return response_id & 0xFFFF0000 | (response_id & 0xFF) << 8 | response_id >> 8 & 0xFF


class _Handler(socketserver.BaseRequestHandler):
    server: "Elm327TcpServer"

    def handle(self) -> None:
        bus = can.ThreadSafeBus(interface="virtual", channel=self.server.can_channel)
        emulator = Elm327Emulator(bus)
        pending = b""
        try:
            while True:
                chunk = self.request.recv(1024)
                if not chunk:
                    return
                pending += chunk
                while b"\r" in pending:
                    line, pending = pending.split(b"\r", 1)
                    text = line.decode("ascii", errors="replace").strip("\n ")
                    self.request.sendall(emulator.handle(text).encode("ascii"))
        except OSError:
            pass
        finally:
            bus.shutdown()


class Elm327TcpServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: Tuple[str, int], can_channel: str):
        self.can_channel = can_channel
        super().__init__(address, _Handler)


def serve(host: str, port: int, can_channel: str) -> Elm327TcpServer:
    """Start the emulator in a background thread and return the server
    (its `server_address` has the real port when `port` is 0)."""
    server = Elm327TcpServer((host, port), can_channel)
    threading.Thread(target=server.serve_forever, daemon=True, name="Elm327Emulator").start()
    logger.info("ELM327 emulator listening on socket://%s:%d", *server.server_address[:2])
    return server
