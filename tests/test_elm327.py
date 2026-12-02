"""ELM327 support: line parsing, the emulator, and the whole path end to end.

The end-to-end tests run Peykan's real tools against the ELM327 emulator
over TCP (the same `socket://` channel a Wi-Fi dongle uses), with the
simulated ECUs behind it: serial protocol, headers, receive filters and
ISO-TP flow control are all exercised. They can't stand in for a real
dongle (clones differ), but they pin down the protocol as Peykan uses it.
"""
import asyncio
import threading
import time

import can
import pytest
from typer.testing import CliRunner

from peykan import cli as cli_module
from peykan import uds
from peykan.bus import make_bus, shutdown_bus
from peykan.config import DEFAULT_DBC_PATH, get_settings
from peykan.elm327 import Elm327Bus, parse_frame_line, receive_address
from peykan.obd import build_request, decode_response, parse_payload, receive_response
from peykan.safety import TransmitGuard
from peykan.simulator import elm327_emulator
from peykan.simulator.elm327_emulator import Elm327Emulator
from peykan.simulator.faults import build_control_frame
from peykan.simulator.runner import run_simulator
from peykan.simulator.uds_ecu import SIM_VIN

SIM_CHANNEL = "elm327_test_vehicle"


# --- protocol helpers ------------------------------------------------------------
def test_parse_frame_lines():
    assert parse_frame_line("7E8 06 41 0D 32 00 00 00 00", extended=False) == (
        0x7E8,
        bytes([0x06, 0x41, 0x0D, 0x32, 0, 0, 0, 0]),
    )
    assert parse_frame_line("18 DA F1 10 03 41 0D 32", extended=True) == (
        0x18DAF110,
        bytes([0x03, 0x41, 0x0D, 0x32]),
    )
    for line in ("NO DATA", "SEARCHING...", "CAN ERROR", "41 0D 32", ""):
        assert parse_frame_line(line, extended=False) is None


def test_receive_address_follows_iso15765_conventions():
    assert receive_address(0x7DF, False) == "7EX"
    assert receive_address(0x7E0, False) == "7E8"
    assert receive_address(0x7E2, False) == "7EA"
    assert receive_address(0x18DB33F1, True) == "18DAF1XX"
    assert receive_address(0x18DA10F1, True) == "18DAF110"
    assert receive_address(0x123, False) is None


# --- emulator, command level ------------------------------------------------------
class _SilentBus:
    def __init__(self):
        self.sent = []

    def send(self, msg):
        self.sent.append(msg)

    def recv(self, timeout=None):
        time.sleep(min(timeout or 0, 0.01))
        return None


def test_emulator_at_commands():
    emulator = Elm327Emulator(_SilentBus())
    assert "ELM327" in emulator.handle("ATZ")
    assert emulator.handle("ATE0").endswith("OK\r\r>")
    assert emulator.handle("ATI") == "ELM327 v1.5\r\r>"
    assert emulator.handle("ATRV").startswith("12.")
    assert emulator.handle("ATSP1") == "?\r\r>"  # not a CAN protocol: not on this car
    assert emulator.handle("ATXYZ") == "?\r\r>"


def test_emulator_sends_raw_frames_with_caf_off():
    bus = _SilentBus()
    emulator = Elm327Emulator(bus)
    for cmd in ("ATE0", "ATSP6", "ATH1", "ATCAF0", "ATSH7E0"):
        emulator.handle(cmd)
    assert "NO DATA" in emulator.handle("0322F190")
    assert bus.sent[-1].arbitration_id == 0x7E0
    assert bytes(bus.sent[-1].data) == bytes([0x03, 0x22, 0xF1, 0x90])


# --- end to end, through the emulator over TCP -------------------------------------
@pytest.fixture(scope="module")
def emulator_url():
    threading.Thread(
        target=run_simulator,
        kwargs={"interface": "virtual", "channel": SIM_CHANNEL},
        daemon=True,
    ).start()
    server = elm327_emulator.serve("127.0.0.1", 0, SIM_CHANNEL)
    time.sleep(0.5)  # let the simulated ECUs start
    yield f"socket://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
def on_elm327(monkeypatch, emulator_url):
    monkeypatch.setenv("PEYKAN_CAN_INTERFACE", "elm327")
    monkeypatch.setenv("PEYKAN_CAN_CHANNEL", emulator_url)
    monkeypatch.setenv("PEYKAN_ALLOW_TRANSMIT", "true")
    monkeypatch.setenv("PEYKAN_DBC_PATH", DEFAULT_DBC_PATH)
    return emulator_url


def _obd(bus, service, pid=None):
    arb_id, data = build_request(service, pid)
    bus.send(can.Message(arbitration_id=arb_id, data=data, is_extended_id=False))
    msg, payload = receive_response(bus, service, 2.0, pid)
    return decode_response(*parse_payload(payload))


def test_obd_requests_through_an_elm327(on_elm327):
    bus = make_bus("elm327", on_elm327)
    try:
        assert isinstance(bus, Elm327Bus)
        assert bus.adapter_version.startswith("ELM327")
        speed = _obd(bus, 0x01, 0x0D)
        assert speed["name"] == "vehicle_speed"
        assert bus.elm_protocol == "6"  # detected on the first request
        assert _obd(bus, 0x01, 0x0C)["unit"] == "rpm"
        # Mode 09 PID 02 is multi-frame: the adapter sends the flow control.
        assert _obd(bus, 0x09, 0x02) == {"name": "vin", "value": SIM_VIN}
    finally:
        shutdown_bus(bus)


def test_mode03_dtcs_through_an_elm327(on_elm327):
    sim = can.Bus(interface="virtual", channel=SIM_CHANNEL)
    bus = make_bus("elm327", on_elm327)
    try:
        assert _obd(bus, 0x03) == {"dtcs": []}
        arb_id, data = build_control_frame("overheat")
        sim.send(can.Message(arbitration_id=arb_id, data=data, is_extended_id=False))
        time.sleep(0.3)
        assert _obd(bus, 0x03) == {"dtcs": ["P0217"]}
    finally:
        arb_id, data = build_control_frame(None)
        sim.send(can.Message(arbitration_id=arb_id, data=data, is_extended_id=False))
        shutdown_bus(bus)
        sim.shutdown()


def test_isotp_and_uds_through_an_elm327(on_elm327):
    settings = get_settings()
    guard = TransmitGuard(settings)
    assert uds.read_vin_obd(settings, guard)["vin"] == SIM_VIN
    with uds.uds_client(settings, guard, "test", write=False) as client:
        dids = {d["name"]: d.get("value") for d in uds.read_dids(client, [0xF190, 0xF40C])}
    assert dids["vin"] == SIM_VIN
    assert isinstance(dids["engine_rpm"], float)


def test_bus_instances_share_one_adapter(on_elm327):
    first = make_bus("elm327", on_elm327)
    listener = make_bus("elm327", on_elm327)
    try:
        _obd(first, 0x01, 0x0D)
        # The other instance sees the request and the answer, like on a bus.
        seen = []
        while (msg := listener.recv(timeout=0.1)) is not None:
            seen.append(msg.arbitration_id)
        assert 0x7DF in seen and 0x7E8 in seen
    finally:
        shutdown_bus(first)
        shutdown_bus(listener)


def test_server_tools_and_polled_snapshot_on_an_elm327(on_elm327, monkeypatch):
    monkeypatch.setenv("PEYKAN_OBD_POLL_INTERVAL_S", "0.2")
    from peykan.server.mcp_server import create_app

    app = create_app()

    def call(name, args):
        result = asyncio.run(app.call_tool(name, args))
        assert not result.is_error, result.content
        return result.structured_content

    speed = call("send_obd_request", {"service": 1, "pid": "0x0D"})
    assert speed["status"] == "success" and speed["decoded"]["name"] == "vehicle_speed"
    assert call("read_vin", {})["vin"] == SIM_VIN
    # The poller (on by default for elm327 with transmitting allowed) feeds
    # the snapshot, since an ELM327 can't listen passively.
    deadline = time.monotonic() + 10
    signals = {}
    while time.monotonic() < deadline and "engine_rpm" not in signals:
        time.sleep(0.3)
        signals = call("get_vehicle_snapshot", {})["signals"]
    assert signals["engine_rpm"]["message"] == "OBD:7E8"
    assert signals["engine_rpm"]["unit"] == "rpm"
    # Routine polling stays out of the visible transmit log.
    log = call("get_transmit_log", {"limit": 50})
    assert all(r["purpose"] != "obd_poll" for r in log["records"])


def test_elm327_check_command(on_elm327):
    result = CliRunner().invoke(cli_module.app, ["elm327", "check", on_elm327])
    assert result.exit_code == 0, result.output
    assert SIM_VIN in result.output
    assert "ISO 15765-4 CAN (11 bit ID, 500 kbaud)" in result.output


def test_elm327_is_read_only_by_default(monkeypatch, on_elm327):
    monkeypatch.delenv("PEYKAN_ALLOW_TRANSMIT")
    result = CliRunner().invoke(
        cli_module.app, ["obd-request", "--service", "0x01", "--pid", "0x0D"]
    )
    assert result.exit_code == 2
    check = CliRunner().invoke(cli_module.app, ["elm327", "check", on_elm327])
    assert check.exit_code == 0 and "PEYKAN_ALLOW_TRANSMIT" in check.output
