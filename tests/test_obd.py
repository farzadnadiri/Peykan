from peykan.obd import (
    decode_dtc,
    decode_dtcs,
    decode_pid_value,
    decode_response,
    encode_dtc,
    parse_response,
    simulate_response,
)


def test_parse_response_mode01_speed():
    # 0x41 0x0D <speed> matches simulate_response's Mode 01 PID 0x0D shape
    data = bytes([3, 0x41, 0x0D, 50, 0, 0, 0, 0])
    service, pid, value_bytes = parse_response(data)
    assert service == 0x41
    assert pid == 0x0D
    assert value_bytes == [50]


def test_parse_response_no_pid_mode03():
    # 0x43 (no DTCs) has no PID byte
    data = bytes([1, 0x43, 0, 0, 0, 0, 0, 0])
    service, pid, value_bytes = parse_response(data)
    assert service == 0x43
    assert pid is None
    assert value_bytes == []


def test_decode_pid_value_speed():
    assert decode_pid_value(0x0D, [50]) == {"name": "vehicle_speed", "value": 50, "unit": "km/h"}


def test_decode_pid_value_coolant_temp():
    # A - 40 per simulate_response's own comment
    assert decode_pid_value(0x05, [130]) == {
        "name": "engine_coolant_temp",
        "value": 90,
        "unit": "degC",
    }


def test_decode_pid_value_unknown_pid_returns_none():
    assert decode_pid_value(0x99, [1, 2, 3]) is None


def test_decode_pid_value_no_pid_returns_none():
    assert decode_pid_value(None, [1, 2, 3]) is None


def test_encode_decode_dtc_roundtrip():
    # P0217 (Engine Overtemp Condition) is a well-known code with a
    # published hex encoding (0x02 0x17) -- confirms this matches the real
    # J2012 wire format, not just an internally-consistent roundtrip.
    assert encode_dtc("P0217") == (0x02, 0x17)
    assert decode_dtc(0x02, 0x17) == "P0217"
    for code in ["P0217", "C0035", "B0001", "U0100"]:
        byte_a, byte_b = encode_dtc(code)
        assert decode_dtc(byte_a, byte_b) == code


def test_decode_dtcs_multiple_codes():
    byte_a1, byte_b1 = encode_dtc("P0217")
    byte_a2, byte_b2 = encode_dtc("C0035")
    assert decode_dtcs([byte_a1, byte_b1, byte_a2, byte_b2]) == ["P0217", "C0035"]


def test_decode_dtcs_empty():
    assert decode_dtcs([]) == []


def test_simulate_response_mode03_with_dtcs():
    # ISO 15765-4 (CAN): 0x43, a count byte, then 2 bytes per code.
    payload = simulate_response(0x03, None, dtcs=["P0217"])
    assert payload == [0x43, 1, 0x02, 0x17]
    assert decode_dtcs(payload[1:]) == ["P0217"]


def test_simulate_response_mode03_no_dtcs():
    assert simulate_response(0x03, None) == [0x43, 0]
    assert simulate_response(0x03, None, dtcs=[]) == [0x43, 0]


def test_decode_response_dispatches_mode03_to_dtcs():
    # With the count byte (real cars over CAN) ...
    assert decode_response(0x43, None, [0x01, 0x02, 0x17]) == {"dtcs": ["P0217"]}
    # ... and without (recordings from Peykan 0.2.x), told apart by length.
    assert decode_response(0x43, None, [0x02, 0x17]) == {"dtcs": ["P0217"]}
    # A real car's "P0300 + padding" reply; 0x0000 padding isn't a code.
    assert decode_response(0x43, None, [0x01, 0x03, 0x00, 0x00, 0x00]) == {"dtcs": ["P0300"]}
    # Pending (Mode 07) and permanent (Mode 0A) codes decode the same way.
    assert decode_response(0x47, None, [0x01, 0x02, 0x17]) == {"dtcs": ["P0217"]}


def test_decode_more_mode01_pids():
    assert decode_pid_value(0x04, [255]) == {
        "name": "calculated_engine_load", "value": 100.0, "unit": "%"
    }
    assert decode_pid_value(0x10, [0x01, 0x2C])["value"] == 3.0  # MAF g/s
    assert decode_pid_value(0x0F, [65])["value"] == 25  # intake air temp
    assert decode_pid_value(0x5E, [0x00, 0xC8])["value"] == 10.0  # fuel rate L/h
    assert decode_pid_value(0x51, [4])["value"] == "diesel"
    # MIL on, 2 DTCs.
    assert decode_pid_value(0x01, [0x82, 0, 0, 0]) == {
        "name": "dtc_count", "value": 2, "mil_on": True
    }


def test_decode_supported_pids_bitmap():
    # BE 1F A8 13 is a commonly published PID 00 answer.
    decoded = decode_pid_value(0x00, [0xBE, 0x1F, 0xA8, 0x13])
    assert decoded["name"] == "supported_pids"
    assert decoded["value"][:4] == ["0x01", "0x03", "0x04", "0x05"]
    assert "0x0C" in decoded["value"] and "0x0D" in decoded["value"]
    assert "0x20" in decoded["value"]  # next range has supported PIDs too


def test_decode_response_vin_and_negative_response():
    vin = b"1MCAN00S0SM000042"
    assert decode_response(0x49, 0x02, [0x01, *vin]) == {"name": "vin", "value": vin.decode()}
    assert decode_response(0x7F, None, [0x01, 0x12]) == {
        "negative_response": "0x12", "service": "0x01"
    }


def test_receive_response_reassembles_multi_frame_replies():
    import can

    from peykan.obd import receive_response

    # Mode 03 with 3 DTCs (8 payload bytes): First Frame + 1 Consecutive Frame.
    payload = [0x43, 3, 0x01, 0x71, 0x03, 0x00, 0x04, 0x20]  # P0171 P0300 P0420
    first = can.Message(arbitration_id=0x7E8, data=[0x10, 8, *payload[:6]], is_extended_id=False)
    consecutive = can.Message(arbitration_id=0x7E8, data=[0x21, *payload[6:], 0, 0, 0, 0, 0])

    class Bus:
        def __init__(self):
            self.inbox = [first]
            self.sent = []

        def send(self, msg):
            self.sent.append(msg)
            self.inbox.append(consecutive)  # the ECU answers the flow control

        def recv(self, timeout=None):
            return self.inbox.pop(0) if self.inbox else None

    bus = Bus()
    msg, data = receive_response(bus, 0x03, 1.0)
    assert msg.arbitration_id == 0x7E8 and list(data) == payload
    assert bus.sent[0].arbitration_id == 0x7E0 and bus.sent[0].data[0] == 0x30
    assert decode_response(0x43, None, list(data[1:])) == {"dtcs": ["P0171", "P0300", "P0420"]}


def test_decode_response_dispatches_other_modes_to_decode_pid_value():
    assert decode_response(0x41, 0x0D, [50]) == decode_pid_value(0x0D, [50])


def test_only_real_answers_count_as_obd_responses():
    import can

    from peykan.obd import build_response_frame, is_response_to, wait_for_response

    _, answer = build_response_frame([0x41, 0x0D, 60])
    _, refused = build_response_frame([0x7F, 0x01, 0x12])
    noise = [
        can.Message(arbitration_id=0x0CF00400, data=bytes(8), is_extended_id=True),  # J1939 EEC1
        can.Message(arbitration_id=0x100, data=bytes(8), is_extended_id=False),  # ENGINE_STATUS
        # An answer to a different service (Mode 09) from the right ECU:
        can.Message(arbitration_id=0x7E8, data=bytes([0x03, 0x49, 0x02, 1, 0, 0, 0, 0])),
    ]
    good = can.Message(arbitration_id=0x7E8, data=answer, is_extended_id=False)
    assert [is_response_to(m, 0x01) for m in noise] == [False, False, False]
    assert is_response_to(good, 0x01)
    negative = can.Message(arbitration_id=0x7E9, data=refused, is_extended_id=False)
    assert is_response_to(negative, 0x01)

    class _Bus:
        def __init__(self, msgs):
            self.msgs = list(msgs)

        def recv(self, timeout=None):
            return self.msgs.pop(0) if self.msgs else None

    assert wait_for_response(_Bus(noise + [good]), 0x01, 1.0) is good
    assert wait_for_response(_Bus(noise), 0x01, 0.3) is None
