from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

OBD_BROADCAST_ID = 0x7DF
OBD_RESPONSE_BASE_ID = 0x7E8  # first ECU response ID

_DTC_CATEGORIES = "PCBU"  # Powertrain / Chassis / Body / Network, per SAE J2012


def encode_dtc(code: str) -> Tuple[int, int]:
    """Encode a J2012-style DTC string (e.g. "P0217") into its 2-byte wire form."""
    category = _DTC_CATEGORIES.index(code[0].upper())
    d1, d2, d3, d4 = (int(c, 16) for c in code[1:5])
    byte_a = (category << 6) | (d1 << 4) | d2
    byte_b = (d3 << 4) | d4
    return byte_a, byte_b


def decode_dtc(byte_a: int, byte_b: int) -> str:
    """Inverse of `encode_dtc`."""
    category = _DTC_CATEGORIES[(byte_a >> 6) & 0x3]
    d1, d2 = (byte_a >> 4) & 0x3, byte_a & 0xF
    d3, d4 = (byte_b >> 4) & 0xF, byte_b & 0xF
    return f"{category}{d1:01X}{d2:01X}{d3:01X}{d4:01X}"


def decode_dtcs(value_bytes: List[int]) -> List[str]:
    """Decode a Mode 03/07/0A response's DTC bytes.

    Over CAN (ISO 15765-4) the codes are preceded by a count byte, so the
    payload after the service byte has odd length: 1 + 2 per code. Peykan
    0.2.x simulators (and older recordings) left the count out; an even
    length is read that way, as bare pairs. Padding codes (0x0000) are
    dropped, as scan tools do."""
    if len(value_bytes) % 2 == 1:
        value_bytes = value_bytes[1:]
    return [
        decode_dtc(value_bytes[i], value_bytes[i + 1])
        for i in range(0, len(value_bytes) - 1, 2)
        if value_bytes[i] or value_bytes[i + 1]
    ]


def _single_frame(payload: List[int]) -> List[int]:
    """Build a single-frame ISO-TP message: [len] + payload, padded to 8 bytes."""
    length = len(payload)
    data = [length & 0xFF] + payload
    while len(data) < 8:
        data.append(0x00)
    return data[:8]


def build_request(service: int, pid: Optional[int] = None) -> Tuple[int, bytes]:
    payload: List[int] = [service]
    if pid is not None:
        payload.append(pid)
    data = _single_frame(payload)
    return (OBD_BROADCAST_ID, bytes(data))


MAX_SINGLE_FRAME_DTCS = 2

# Mode 01 PIDs `simulate_response` implements.
SUPPORTED_MODE01_PIDS = [0x05, 0x0C, 0x0D, 0x2F, 0x42, 0x51]


def _supported_mask(base: int, pids: List[int]) -> Tuple[int, int, int, int]:
    """4-byte bitmap answering "supported PIDs" request `base` (0x00, 0x20,
    0x40, ...): bit 31 is PID base+1, bit 0 is base+0x20, which also flags
    that the next range has supported PIDs of its own."""
    mask = 0
    for pid in pids:
        if base < pid <= base + 0x20:
            mask |= 1 << (32 - (pid - base))
    if any(pid > base + 0x20 for pid in pids):
        mask |= 1
    return (mask >> 24 & 0xFF, mask >> 16 & 0xFF, mask >> 8 & 0xFF, mask & 0xFF)


def simulate_response(
    service: int,
    pid: Optional[int],
    dtcs: Optional[List[str]] = None,
    state: Any = None,
) -> Optional[List[int]]:
    """Return payload bytes (without length) for a given OBD-II request.

    A small subset, as single-frame responses. `dtcs` is the currently
    active fault codes (see `simulator/faults.py`); a single-frame response
    fits at most 3 (7 payload bytes: 1 for the service id + 2 per code).
    `state` is the simulator's `DrivingState` (fault effects applied); when
    given, Mode 01 values are live rather than fixed demo values. The VIN
    (Mode 09 PID 02) is multi-frame and answered by the ISO-TP ECU in
    `simulator/uds_ecu.py` instead.
    """
    if service == 0x01:
        if pid in (0x00, 0x20, 0x40):
            return [0x41, pid, *_supported_mask(pid, SUPPORTED_MODE01_PIDS)]
        if pid == 0x05:  # Coolant temp = A-40
            temp_c = state.engine_temp_c if state is not None else 90
            return [0x41, 0x05, _byte(round(temp_c) + 40)]
        if pid == 0x0C:  # Engine RPM = (256A+B)/4
            raw = int(round((state.rpm if state is not None else 800) * 4))
            raw = max(0, min(raw, 0xFFFF))
            return [0x41, 0x0C, raw >> 8, raw & 0xFF]
        if pid == 0x0D:  # Speed km/h
            return [0x41, 0x0D, _byte(round(state.speed_kph if state is not None else 50))]
        if pid == 0x2F:  # Fuel tank level input % = 100/255 * A
            level_pct = state.fuel_pct if state is not None else 50
            return [0x41, 0x2F, _byte(round(level_pct * 255 / 100))]
        if pid == 0x42:  # Control module voltage = (256A+B)/1000 V
            raw = int(round((state.battery_v if state is not None else 14.2) * 1000))
            return [0x41, 0x42, (raw >> 8) & 0xFF, raw & 0xFF]
        if pid == 0x51:  # Fuel type (1 = gasoline)
            return [0x41, 0x51, 0x01]
    if service == 0x03:  # DTCs: count byte, then 2 bytes per code (ISO 15765-4)
        codes = (dtcs or [])[:MAX_SINGLE_FRAME_DTCS]
        payload = [0x43, len(codes)]
        for code in codes:
            payload.extend(encode_dtc(code))
        return payload
    if service == 0x09:
        if pid == 0x00:
            return [0x49, 0x00, *_supported_mask(0x00, [0x02, 0x0A])]
        if pid == 0x0A:  # ECU name (ASCII), simple short name in single frame
            name = b"MCP-ECU"
            return [0x49, 0x0A] + list(name[:5])  # truncate to fit single-frame demo
    return None


def _byte(value: float) -> int:
    return int(max(0, min(255, value)))


def parse_request(data: Union[bytes, bytearray]) -> Tuple[int, Optional[int]]:
    """Parse a single-frame request and return (service, pid)."""
    if not data:
        return (0, None)
    length = data[0]
    payload = list(data[1:1 + length])
    if not payload:
        return (0, None)
    service = payload[0]
    pid = payload[1] if len(payload) > 1 else None
    return (service, pid)


def build_response_frame(
    payload: List[int],
    responder_id: int = OBD_RESPONSE_BASE_ID,
) -> Tuple[int, bytes]:
    data = _single_frame(payload)
    return (responder_id, bytes(data))


def _response_service_byte(data: bytes) -> Optional[int]:
    """The service byte of a single frame or ISO-TP First Frame, else None."""
    if len(data) >= 2 and 1 <= data[0] <= 7:  # single frame
        return data[1]
    if len(data) >= 3 and data[0] >> 4 == 0x1:  # first frame (12-bit length)
        return data[2]
    return None


def is_response_to(msg: Any, service: int, pid: Optional[int] = None) -> bool:
    """Whether a received frame is an ECU's answer to OBD-II `service`:
    from a response ID (0x7E8-0x7EF, 11-bit) and carrying either the
    positive response (service + 0x40) or a negative response (0x7F) for
    it, as a single frame or the first frame of a multi-frame reply.
    Anything else on the bus -- periodic ECU traffic, J1939 -- isn't. With
    `pid` (Modes 01/02/09 echo it), an answer about another PID isn't
    either: someone else's request (e.g. the OBD poller's) may be in flight."""
    if getattr(msg, "is_extended_id", False):
        return False
    if not OBD_RESPONSE_BASE_ID <= msg.arbitration_id <= OBD_RESPONSE_BASE_ID + 7:
        return False
    data = bytes(msg.data)
    first = _response_service_byte(data)
    offset = 2 if data[0] >> 4 == 0 else 3
    if first == service + 0x40:
        return pid is None or (len(data) > offset and data[offset] == pid)
    return first == 0x7F and len(data) > offset and data[offset] == service


def wait_for_response(
    bus: Any, service: int, timeout_s: float, pid: Optional[int] = None
) -> Any:
    """First frame answering `service` within `timeout_s`, or None."""
    end = time.monotonic() + timeout_s
    while True:
        remaining = end - time.monotonic()
        if remaining <= 0:
            return None
        msg = bus.recv(timeout=min(remaining, 0.1))
        if msg is not None and is_response_to(msg, service, pid):
            return msg


def receive_response(
    bus: Any, service: int, timeout_s: float, pid: Optional[int] = None
) -> Optional[Tuple[Any, bytes]]:
    """The first frame answering OBD-II `service` and the full response
    payload (service byte onward), reassembling ISO-TP multi-frame replies (more
    than 2 DTCs, the VIN): after a First Frame, a Flow Control frame goes
    to the responding ECU's request ID (response ID - 8) and the consecutive
    frames are collected. None on timeout."""
    import can  # local: keeps the protocol helpers above importable without python-can

    first = wait_for_response(bus, service, timeout_s, pid)
    if first is None:
        return None
    data = bytes(first.data)
    if data[0] >> 4 == 0:
        return first, data[1:1 + data[0]]
    length = (data[0] & 0x0F) << 8 | data[1]
    payload = bytearray(data[2:])
    bus.send(
        can.Message(
            arbitration_id=first.arbitration_id - 8,
            data=[0x30, 0x00, 0x00, 0, 0, 0, 0, 0],
            is_extended_id=False,
        )
    )
    expected_sn = 1
    end = time.monotonic() + timeout_s
    while len(payload) < length:
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"multi-frame OBD response stopped after {len(payload)} of {length} bytes"
            )
        msg = bus.recv(timeout=min(remaining, 0.1))
        if msg is None or msg.arbitration_id != first.arbitration_id:
            continue
        frame = bytes(msg.data)
        if not frame or frame[0] >> 4 != 0x2:
            continue
        if frame[0] & 0x0F != expected_sn:
            raise ValueError("multi-frame OBD response arrived out of sequence")
        payload.extend(frame[1:])
        expected_sn = (expected_sn + 1) & 0x0F
    return first, bytes(payload[:length])


def parse_payload(
    payload: Union[bytes, bytearray, List[int]],
) -> Tuple[int, Optional[int], List[int]]:
    """Like `parse_response`, for a payload without the ISO-TP PCI byte."""
    payload = list(payload)
    if not payload:
        return (0, None, [])
    response_service = payload[0]
    if response_service in (0x41, 0x49) and len(payload) > 1:
        return (response_service, payload[1], payload[2:])
    return (response_service, None, payload[1:])


def parse_response(data: Union[bytes, bytearray]) -> Tuple[int, Optional[int], List[int]]:
    """Parse a single-frame OBD-II response.

    Returns (response_service, pid, value_bytes). `response_service` is the
    request service + 0x40 (e.g. 0x41 for a Mode 01 reply); `pid` is present
    for Mode 01/09 replies, None otherwise.
    """
    data = bytes(data)
    if not data:
        return (0, None, [])
    return parse_payload(data[1:1 + data[0]])


FUEL_TYPES = {
    1: "gasoline", 2: "methanol", 3: "ethanol", 4: "diesel", 5: "lpg", 6: "cng",
    7: "propane", 8: "electric", 9: "bifuel_gasoline", 10: "bifuel_methanol",
    11: "bifuel_ethanol", 12: "bifuel_lpg", 13: "bifuel_cng", 14: "bifuel_propane",
    15: "bifuel_electricity", 16: "bifuel_electric_combustion", 17: "hybrid_gasoline",
    18: "hybrid_ethanol", 19: "hybrid_diesel", 20: "hybrid_electric",
    21: "hybrid_electric_combustion", 22: "hybrid_regenerative", 23: "bifuel_diesel",
}


def _u16(b: List[int]) -> int:
    return b[0] * 256 + b[1]


def _pct(b: List[int]) -> float:
    return round(b[0] * 100 / 255, 1)


def _trim(b: List[int]) -> float:
    return round((b[0] - 128) * 100 / 128, 1)


# Mode 01 PID -> (name, unit, value bytes needed, formula), per SAE J1979.
MODE01_PIDS: Dict[int, Tuple[str, str, int, Callable[[List[int]], Any]]] = {
    0x04: ("calculated_engine_load", "%", 1, _pct),
    0x05: ("engine_coolant_temp", "degC", 1, lambda b: b[0] - 40),
    0x06: ("short_term_fuel_trim_bank1", "%", 1, _trim),
    0x07: ("long_term_fuel_trim_bank1", "%", 1, _trim),
    0x08: ("short_term_fuel_trim_bank2", "%", 1, _trim),
    0x09: ("long_term_fuel_trim_bank2", "%", 1, _trim),
    0x0A: ("fuel_pressure", "kPa", 1, lambda b: b[0] * 3),
    0x0B: ("intake_manifold_pressure", "kPa", 1, lambda b: b[0]),
    0x0C: ("engine_rpm", "rpm", 2, lambda b: _u16(b) / 4),
    0x0D: ("vehicle_speed", "km/h", 1, lambda b: b[0]),
    0x0E: ("timing_advance", "deg", 1, lambda b: b[0] / 2 - 64),
    0x0F: ("intake_air_temp", "degC", 1, lambda b: b[0] - 40),
    0x10: ("maf_air_flow_rate", "g/s", 2, lambda b: _u16(b) / 100),
    0x11: ("throttle_position", "%", 1, _pct),
    0x1F: ("run_time_since_engine_start", "s", 2, _u16),
    0x21: ("distance_with_mil_on", "km", 2, _u16),
    0x2C: ("commanded_egr", "%", 1, _pct),
    0x2F: ("fuel_tank_level", "%", 1, _pct),
    0x30: ("warmups_since_codes_cleared", "", 1, lambda b: b[0]),
    0x31: ("distance_since_codes_cleared", "km", 2, _u16),
    0x33: ("barometric_pressure", "kPa", 1, lambda b: b[0]),
    0x42: ("control_module_voltage", "V", 2, lambda b: _u16(b) / 1000),
    0x43: ("absolute_load", "%", 2, lambda b: round(_u16(b) * 100 / 255, 1)),
    0x44: ("commanded_lambda", "", 2, lambda b: round(_u16(b) * 2 / 65536, 3)),
    0x45: ("relative_throttle_position", "%", 1, _pct),
    0x46: ("ambient_air_temp", "degC", 1, lambda b: b[0] - 40),
    0x47: ("absolute_throttle_position_b", "%", 1, _pct),
    0x49: ("accelerator_pedal_position_d", "%", 1, _pct),
    0x4A: ("accelerator_pedal_position_e", "%", 1, _pct),
    0x4C: ("commanded_throttle_actuator", "%", 1, _pct),
    0x4D: ("time_run_with_mil_on", "min", 2, _u16),
    0x4E: ("time_since_codes_cleared", "min", 2, _u16),
    0x51: ("fuel_type", "", 1, lambda b: FUEL_TYPES.get(b[0], f"unknown(0x{b[0]:02x})")),
    0x52: ("ethanol_fuel_percent", "%", 1, _pct),
    0x5A: ("relative_accelerator_pedal_position", "%", 1, _pct),
    0x5B: ("hybrid_battery_remaining_life", "%", 1, _pct),
    0x5C: ("engine_oil_temp", "degC", 1, lambda b: b[0] - 40),
    0x5E: ("engine_fuel_rate", "L/h", 2, lambda b: _u16(b) / 20),
    0xA6: ("odometer", "km", 4, lambda b: (b[0] << 24 | b[1] << 16 | b[2] << 8 | b[3]) / 10),
}
SUPPORTED_PID_RANGES = (0x00, 0x20, 0x40, 0x60, 0x80, 0xA0, 0xC0)

# Live values worth polling on a real car (see Settings.obd_poll_pids):
# what a dashboard shows, and all common to petrol and diesel engines.
DEFAULT_POLL_PIDS = [0x0C, 0x0D, 0x05, 0x04, 0x11, 0x0F, 0x2F, 0x42, 0x01]


def decode_supported_pids(base: int, value_bytes: List[int]) -> List[int]:
    """PIDs flagged in a "supported PIDs" bitmap (PID 0x00, 0x20, ...)."""
    mask = int.from_bytes(bytes(value_bytes[:4]).ljust(4, b"\0"), "big")
    return [base + i for i in range(1, 33) if mask & (1 << (32 - i))]


def decode_pid_value(pid: Optional[int], value_bytes: List[int]) -> Optional[Dict[str, Any]]:
    """Human-friendly decode of a Mode 01 value per SAE J1979.

    Unknown PIDs (or too few bytes) return None rather than guessing.
    """
    if pid is None or not value_bytes:
        return None
    if pid in SUPPORTED_PID_RANGES and len(value_bytes) >= 4:
        supported = decode_supported_pids(pid, value_bytes)
        return {"name": "supported_pids", "value": [f"0x{p:02X}" for p in supported]}
    if pid == 0x01 and len(value_bytes) >= 1:  # monitor status since DTCs cleared
        return {
            "name": "dtc_count",
            "value": value_bytes[0] & 0x7F,
            "mil_on": bool(value_bytes[0] & 0x80),
        }
    entry = MODE01_PIDS.get(pid)
    if entry is None or len(value_bytes) < entry[2]:
        return None
    name, unit, _, formula = entry
    result: Dict[str, Any] = {"name": name, "value": formula(value_bytes)}
    if unit:
        result["unit"] = unit
    return result


def decode_response(
    response_service: int, pid: Optional[int], value_bytes: List[int]
) -> Optional[Dict[str, Any]]:
    """Best-effort decode dispatching on response service: Mode 03 (0x43)
    responses carry DTCs rather than a PID'd value, so `decode_pid_value`
    (which expects a `pid`) doesn't apply to them."""
    if response_service in (0x43, 0x47, 0x4A):  # stored / pending / permanent
        return {"dtcs": decode_dtcs(value_bytes)}
    if response_service == 0x7F and len(value_bytes) >= 2:
        return {
            "negative_response": f"0x{value_bytes[1]:02X}",
            "service": f"0x{value_bytes[0]:02X}",
        }
    if response_service == 0x49 and pid == 0x02 and value_bytes:
        vin = bytes(value_bytes[1:]).decode("ascii", errors="replace").strip("\x00 ")
        return {"name": "vin", "value": vin}
    if response_service == 0x49 and pid in SUPPORTED_PID_RANGES:
        return decode_pid_value(pid, value_bytes)
    if response_service != 0x41:
        return None
    return decode_pid_value(pid, value_bytes)
