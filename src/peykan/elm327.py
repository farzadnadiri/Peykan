"""ELM327 OBD-II adapters as a python-can bus (`PEYKAN_CAN_INTERFACE=elm327`).

The ELM327 (and its many ~$15 Bluetooth, USB and Wi-Fi clones) isn't a CAN
interface: it's a serial command interpreter. You type hex bytes, it sends
them as one CAN frame, prints whatever frames come back until its timeout,
and shows a `>` prompt. This module hides that behind python-can's `BusABC`,
so every existing tool (OBD requests, ISO-TP/UDS via can-isotp, the transmit
guard) runs on it unchanged:

* `send()` sets the header (`ATSH`) and receive filter (`ATCRA`) for the
  frame's ID, writes the data bytes and queues the response frames it
  prints, which `recv()` then returns.
* Raw mode: headers on (`ATH1`) and CAN auto-formatting off (`ATCAF0`), so
  frames go out byte-for-byte as given (PCI byte included) and responses
  come back whole. That's what lets can-isotp do multi-frame transfers.
* Flow control: the adapter answers a First Frame with a Flow Control frame
  itself (`ATCFC1`, its default) while it's still listening; by the time
  can-isotp's own FC frame reaches `send()` the consecutive frames have
  already arrived, so FC frames are dropped here rather than sent twice.
* One serial connection per port, shared by every Bus instance opened on it
  (the server opens several at once: the live-state listener, each tool
  call); frames are delivered to all of them, like the virtual bus does.

Limits: it only hears replies to its own requests (no passive bus
monitoring), one request at a time, at serial-link speed; CAN protocols only
(ISO 15765-4: most cars from 2008 in the US, 2004 petrol / 2007 diesel in
the EU). Bluetooth Low Energy dongles aren't serial ports and aren't
supported; classic Bluetooth (SPP), USB and Wi-Fi (`socket://host:port`)
are. Channels are anything pyserial's `serial_for_url` accepts.
"""
from __future__ import annotations

import logging
import queue
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import can

logger = logging.getLogger(__name__)

PROMPT = b">"
DEFAULT_BAUDRATE = 38400

# ELM327 protocol number -> (description, uses 29-bit IDs).
CAN_PROTOCOLS: Dict[str, Tuple[str, bool]] = {
    "6": ("ISO 15765-4 CAN (11 bit ID, 500 kbaud)", False),
    "7": ("ISO 15765-4 CAN (29 bit ID, 500 kbaud)", True),
    "8": ("ISO 15765-4 CAN (11 bit ID, 250 kbaud)", False),
    "9": ("ISO 15765-4 CAN (29 bit ID, 250 kbaud)", True),
    "A": ("SAE J1939 CAN (29 bit ID, 250 kbaud)", True),
}
NON_CAN_PROTOCOLS = {
    "1": "SAE J1850 PWM",
    "2": "SAE J1850 VPW",
    "3": "ISO 9141-2",
    "4": "ISO 14230-4 KWP (5 baud init)",
    "5": "ISO 14230-4 KWP (fast init)",
}

# Lines the adapter prints instead of frames. "NO DATA" just means nothing
# answered (normal for an unsupported PID); the rest are failures.
NO_DATA = "NO DATA"
ERRORS = (
    "?",
    "CAN ERROR",
    "BUS ERROR",
    "BUS BUSY",
    "BUS INIT",
    "UNABLE TO CONNECT",
    "FB ERROR",
    "DATA ERROR",
    "LV RESET",
    "ACT ALERT",
    "ERR",
)
WARNINGS = ("BUFFER FULL", "<RX ERROR", "<DATA ERROR", "STOPPED")

_HEX_TOKEN = re.compile(r"^[0-9A-F]+$")


class Elm327Error(can.CanOperationError):
    pass


def _is_flow_control(msg: can.Message) -> bool:
    return len(msg.data) > 0 and msg.data[0] >> 4 == 0x3


def receive_address(arbitration_id: int, extended: bool) -> Optional[str]:
    """The `ATCRA` pattern (X = any hex digit) for replies to a request sent
    on `arbitration_id`, per the ISO 15765-4 addressing conventions; None
    when there is no convention (the adapter's automatic filter is used)."""
    if not extended:
        if arbitration_id == 0x7DF:  # functional: any ECU 0x7E8-0x7EF
            return "7EX"
        if 0x7E0 <= arbitration_id <= 0x7E7:  # physical: request + 8
            return f"{arbitration_id + 8:03X}"
        return None
    priority = arbitration_id >> 24 & 0xFF
    pf = arbitration_id >> 16 & 0xFF
    target, source = arbitration_id >> 8 & 0xFF, arbitration_id & 0xFF
    if pf == 0xDB:  # functional (e.g. 18DB33F1): any ECU answering the tester
        return f"{priority:02X}DA{source:02X}XX"
    if pf == 0xDA:  # physical: the same PGN with the addresses swapped
        return f"{priority:02X}DA{source:02X}{target:02X}"
    return None


def parse_frame_line(line: str, extended: bool) -> Optional[Tuple[int, bytes]]:
    """One response line in headers-on, spaces-on, raw (CAF0) format:
    `7E8 10 14 49 02 01 31 4D 43` (11-bit) or `18 DA F1 10 03 41 0D 32`
    (29-bit). None for anything that isn't a frame."""
    tokens = line.split()
    if not tokens or not all(_HEX_TOKEN.match(t) for t in tokens):
        return None
    if extended:
        if len(tokens) < 4 or any(len(t) != 2 for t in tokens[:4]):
            return None
        arbitration_id = int("".join(tokens[:4]), 16) & 0x1FFFFFFF
        data_tokens = tokens[4:]
    else:
        if len(tokens[0]) != 3:
            return None
        arbitration_id = int(tokens[0], 16)
        data_tokens = tokens[1:]
    if len(data_tokens) > 8 or any(len(t) != 2 for t in data_tokens):
        return None
    return arbitration_id, bytes(int(t, 16) for t in data_tokens)


class _Link:
    """One serial connection to an adapter, shared by every Elm327Bus on it."""

    def __init__(self, channel: str, baudrate: int, protocol: str):
        try:
            import serial  # pyserial
        except ImportError as e:  # pragma: no cover - pyserial is a dependency
            raise can.CanInterfaceNotImplementedError(
                "The elm327 interface needs pyserial (pip install pyserial)"
            ) from e
        self.channel = channel
        self.refs = 0
        self.lock = threading.RLock()
        self.views: List["Elm327Bus"] = []
        self.version = ""
        self.protocol: Optional[str] = None  # detected/configured protocol digit
        self._wanted_protocol = protocol.upper().strip()
        self._header: Optional[Tuple[int, bool]] = None
        self._rx_filter: Optional[str] = None
        try:
            self.port = serial.serial_for_url(channel, baudrate=baudrate, timeout=0.05)
        except Exception as e:
            raise can.CanInitializationError(
                f"Could not open ELM327 adapter on {channel!r}: {e}"
            ) from e
        try:
            self._initialise()
        except Exception:
            self.close()
            raise

    # --- low level --------------------------------------------------------
    def command(self, cmd: str, timeout: float = 5.0) -> List[str]:
        """Send one command line and return the adapter's response lines
        (echo, blanks and the prompt removed)."""
        with self.lock:
            try:
                self.port.reset_input_buffer()
            except Exception:
                pass
            self.port.write(cmd.encode("ascii") + b"\r")
            self.port.flush()
            buffer = b""
            deadline = time.monotonic() + timeout
            while PROMPT not in buffer:
                if time.monotonic() > deadline:
                    raise Elm327Error(
                        f"ELM327 on {self.channel!r} did not answer {cmd!r} within {timeout:.0f}s"
                    )
                buffer += self.port.read(self.port.in_waiting or 1)
            text = buffer.split(PROMPT)[0].decode("ascii", errors="replace")
        lines = [line.strip() for line in re.split(r"[\r\n]+", text)]
        squashed = cmd.replace(" ", "").upper()
        return [
            line
            for line in lines
            if line and line.replace(" ", "").upper() != squashed and line != "SEARCHING..."
        ]

    def _expect_ok(self, cmd: str) -> None:
        lines = self.command(cmd)
        if "OK" not in lines:
            raise Elm327Error(f"ELM327 rejected {cmd!r}: {' / '.join(lines) or 'no answer'}")

    def _initialise(self) -> None:
        # A stray CR flushes any half-typed command a previous session left.
        self.port.write(b"\r")
        time.sleep(0.1)
        self.port.reset_input_buffer()
        reset = self.command("ATZ", timeout=5.0)
        self.version = next((line for line in reset if "ELM" in line.upper()), " ".join(reset))
        if not self.version:
            raise Elm327Error(f"No ELM327 answered on {self.channel!r}")
        for cmd in ("ATE0", "ATL0", "ATS1", "ATH1", "ATCFC1", "ATAT1"):
            self._expect_ok(cmd)
        if self._wanted_protocol in ("", "0", "AUTO"):
            self._expect_ok("ATSP0")  # detected on first transmit, see ensure_protocol
        else:
            if self._wanted_protocol not in CAN_PROTOCOLS:
                raise Elm327Error(
                    f"ELM327 protocol {self._wanted_protocol!r} is not a CAN protocol "
                    f"Peykan supports ({', '.join(CAN_PROTOCOLS)})"
                )
            self._expect_ok(f"ATSP{self._wanted_protocol}")
            self._expect_ok("ATCAF0")
            self.protocol = self._wanted_protocol
        logger.info("ELM327 on %s: %s", self.channel, self.version)

    def ensure_protocol(self) -> str:
        """Detect the vehicle's protocol on first use. The adapter searches
        by sending a standard OBD-II "supported PIDs" request (Mode 01 PID
        00), so this only runs once a frame has passed the transmit guard."""
        with self.lock:
            if self.protocol is not None:
                return self.protocol
            lines = self.command("0100", timeout=20.0)
            failure = next((line for line in lines if line.startswith(ERRORS)), None)
            if failure:
                raise Elm327Error(
                    f"ELM327 could not connect to the vehicle ({failure}). Is the ignition on?"
                )
            number = "".join(self.command("ATDPN")).upper().lstrip("A")
            if number in NON_CAN_PROTOCOLS:
                raise Elm327Error(
                    f"This vehicle uses {NON_CAN_PROTOCOLS[number]}, not CAN; Peykan's "
                    "ELM327 support needs a CAN (ISO 15765-4) vehicle."
                )
            if number not in CAN_PROTOCOLS:
                raise Elm327Error(f"ELM327 reported unknown protocol {number!r}")
            self._expect_ok("ATCAF0")
            self.protocol = number
            logger.info("ELM327 protocol: %s", CAN_PROTOCOLS[number][0])
            return number

    @property
    def extended(self) -> bool:
        return CAN_PROTOCOLS[self.ensure_protocol()][1]

    # --- frames -------------------------------------------------------------
    def transmit(self, msg: can.Message, sender: "Elm327Bus") -> None:
        if msg.is_remote_frame or msg.is_fd or len(msg.data) == 0:
            raise Elm327Error("ELM327 can only send classic data frames with 1-8 bytes")
        if _is_flow_control(msg):
            return  # the adapter already sent its own (ATCFC1); see module doc
        with self.lock:
            extended = self.extended
            if bool(msg.is_extended_id) != extended:
                raise Elm327Error(
                    f"Cannot send a {'29' if msg.is_extended_id else '11'}-bit frame: the "
                    f"adapter is on {CAN_PROTOCOLS[self.protocol or '6'][0]} "
                    "(set PEYKAN_ELM327_PROTOCOL)"
                )
            self._set_header(msg.arbitration_id, extended)
            lines = self.command("".join(f"{b:02X}" for b in msg.data), timeout=10.0)
        self._deliver(msg, exclude=sender)
        for line in lines:
            if line == NO_DATA:
                continue
            frame = parse_frame_line(line, extended)
            if frame is not None:
                self._deliver(
                    can.Message(
                        timestamp=time.time(),
                        arbitration_id=frame[0],
                        data=frame[1],
                        is_extended_id=extended,
                        channel=self.channel,
                    )
                )
            elif line.startswith(ERRORS):
                raise Elm327Error(f"ELM327: {line}")
            elif line.startswith(WARNINGS):
                logger.warning("ELM327: %s", line)
            else:
                logger.debug("ELM327: ignoring line %r", line)

    def _set_header(self, arbitration_id: int, extended: bool) -> None:
        if self._header != (arbitration_id, extended):
            if extended:
                self._expect_ok(f"ATCP{arbitration_id >> 24 & 0x1F:02X}")
                self._expect_ok(f"ATSH{arbitration_id & 0xFFFFFF:06X}")
            else:
                self._expect_ok(f"ATSH{arbitration_id:03X}")
            self._header = (arbitration_id, extended)
        wanted = receive_address(arbitration_id, extended)
        if wanted != self._rx_filter:
            self._expect_ok(f"ATCRA{wanted}" if wanted else "ATAR")
            self._rx_filter = wanted

    def _deliver(self, msg: can.Message, exclude: Optional["Elm327Bus"] = None) -> None:
        for view in list(self.views):
            if view is not exclude:
                view._queue.put(msg)

    def close(self) -> None:
        try:
            self.port.close()
        except Exception:
            pass


_links: Dict[str, _Link] = {}
_links_lock = threading.Lock()


class Elm327Bus(can.BusABC):
    """python-can bus over an ELM327 adapter. Registered with python-can as
    interface "elm327", so `can.Bus(interface="elm327", channel="COM5")`
    works too."""

    def __init__(
        self,
        channel: Any,
        can_filters: Any = None,
        baudrate: int = DEFAULT_BAUDRATE,
        protocol: str = "auto",
        **kwargs: Any,
    ):
        if not channel:
            raise can.CanInitializationError(
                "The elm327 interface needs a channel: a serial port such as COM5, "
                "/dev/rfcomm0 or /dev/ttyUSB0, or socket://192.168.0.10:35000 for Wi-Fi"
            )
        self._queue: "queue.Queue[can.Message]" = queue.Queue()
        self._channel_name = str(channel)
        with _links_lock:
            link = _links.get(self._channel_name)
            if link is None:
                link = _Link(self._channel_name, int(baudrate), str(protocol))
                _links[self._channel_name] = link
            link.refs += 1
            link.views.append(self)
        self._link = link
        self.channel_info = f"ELM327 on {self._channel_name}"
        kwargs.pop("bitrate", None)  # the adapter picks its own (see protocol)
        super().__init__(channel=channel, can_filters=can_filters, **kwargs)

    @property
    def adapter_version(self) -> str:
        return self._link.version

    @property
    def elm_protocol(self) -> Optional[str]:
        """The ELM327 protocol number once known (see CAN_PROTOCOLS)."""
        return self._link.protocol

    def adapter_command(self, cmd: str, timeout: float = 5.0) -> List[str]:
        """Send a raw AT command (e.g. "ATRV" for battery voltage)."""
        return self._link.command(cmd, timeout)

    def detect_protocol(self) -> str:
        return self._link.ensure_protocol()

    def send(self, msg: can.Message, timeout: Optional[float] = None) -> None:
        self._link.transmit(msg, self)

    def _recv_internal(self, timeout: Optional[float]) -> Tuple[Optional[can.Message], bool]:
        try:
            return self._queue.get(timeout=timeout), False
        except queue.Empty:
            return None, False

    def shutdown(self) -> None:
        if self._is_shutdown:
            return
        super().shutdown()
        with _links_lock:
            link = self._link
            if self in link.views:
                link.views.remove(self)
            link.refs -= 1
            if link.refs <= 0:
                link.close()
                _links.pop(self._channel_name, None)
