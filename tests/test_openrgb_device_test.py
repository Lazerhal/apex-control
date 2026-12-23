"""The OpenRGB device test (windows/morpheus_agent/device_test.py), against a stand-in for
OpenRGB's SDK server that answers as its documentation says (Documentation/OpenRGBSDK.md)."""
import json
import socket
import struct
import threading

import pytest

from windows.morpheus_agent import actions, device_test as dt


def text(s: str) -> bytes:
    raw = s.encode() + b"\x00"
    return struct.pack("<H", len(raw)) + raw


def describe(name, vendor, kind, zones, version=3, modes=2, matrix=False):
    """A REQUEST_CONTROLLER_DATA answer. zones: [(name, leds)]."""
    body = struct.pack("<i", kind) + text(name) + (text(vendor) if version >= 1 else b"")
    body += text("desc") + text("1.0") + text("SN") + text("HID: x")
    body += struct.pack("<Hi", modes, 0)
    for m in range(modes):
        body += text(f"Mode {m}") + struct.pack("<iIII", m, 0, 0, 0)
        if version >= 3:
            body += struct.pack("<II", 0, 100)
        body += struct.pack("<III", 0, 1, 0)
        if version >= 3:
            body += struct.pack("<I", 100)
        body += struct.pack("<II", 0, 1) + struct.pack("<H", 1) + b"\x01\x02\x03\x00"
    body += struct.pack("<H", len(zones))
    for zname, count in zones:
        body += text(zname) + struct.pack("<iIII", 1, 0, 120, count)
        if matrix:
            body += struct.pack("<HII", 8 + 2 * 1 * 4, 1, 2) + struct.pack("<II", 0, 1)
        else:
            body += struct.pack("<H", 0)
    leds = sum(c for _, c in zones)
    body += struct.pack("<H", leds) + b"".join(text(f"LED {i}") + struct.pack("<I", i)
                                               for i in range(leds))
    body += struct.pack("<H", leds) + b"\x00\x00\x00\x00" * leds
    return struct.pack("<I", 4 + len(body)) + body


DEVICES = [("Corsair iCUE LINK System Hub", "Corsair", 3, [("QX fan 1", 34), ("Pump", 24)]),
           ("ASUS ROG STRIX B650E", "ASUS", 0, [("Aura header", 0), ("Back I/O", 8)]),
           ("Kingston Fury RAM", "Kingston", 1, [("DIMM", 12)])]


class FakeOpenRgb:
    def __init__(self, devices=DEVICES, version=4):
        self.devices, self.version = devices, version
        self.custom, self.updates = [], []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def reply(self, conn, kind, data, device=0):
        conn.sendall(actions.MAGIC + struct.pack("<III", device, kind, len(data)) + data)

    def serve(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self.talk, args=(conn,), daemon=True).start()

    def talk(self, conn):
        with conn:
            agreed = 0
            while True:
                try:
                    head = actions._read(conn, 16)
                except actions.Failed:
                    return
                device, kind, size = struct.unpack("<III", head[4:])
                data = actions._read(conn, size) if size else b""
                if kind == actions.REQUEST_PROTOCOL_VERSION:
                    agreed = min(self.version, struct.unpack("<I", data)[0])
                    self.reply(conn, kind, struct.pack("<I", self.version))
                elif kind == dt.REQUEST_CONTROLLER_COUNT:
                    self.reply(conn, kind, struct.pack("<I", len(self.devices)))
                elif kind == dt.REQUEST_CONTROLLER_DATA:
                    assert struct.unpack("<I", data)[0] == agreed
                    name, vendor, dtype, zones = self.devices[device]
                    self.reply(conn, kind, describe(name, vendor, dtype, zones, version=agreed),
                               device)
                elif kind == dt.SET_CUSTOM_MODE:
                    self.custom.append(device)
                elif kind == dt.UPDATE_LEDS:
                    (count,) = struct.unpack_from("<H", data, 4)
                    assert struct.unpack_from("<I", data)[0] == len(data) == 6 + 4 * count
                    colours = [tuple(data[6 + 4 * i:9 + 4 * i]) for i in range(count)]
                    self.updates.append((device, colours))


class Answers:
    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def __call__(self, question):
        self.asked.append(question)
        return self.answers.pop(0)


def test_a_device_description_is_read_for_each_protocol():
    for version in (0, 1, 2, 3):
        data = describe("Hub", "Corsair", 3, [("a", 2), ("b", 3)], version=version, matrix=True)
        d = dt.parse_device(4, data, version)
        assert (d.index, d.name, d.kind, d.leds) == (4, "Hub", "cooler", 5)
        assert d.vendor == ("Corsair" if version >= 1 else "")
        assert [(z.name, z.leds, z.start) for z in d.zones] == [("a", 2, 0), ("b", 3, 2)]
    with pytest.raises(actions.Failed, match="cut short"):
        dt.parse_device(0, describe("Hub", "Corsair", 3, [("a", 2)])[:40], 3)


def test_every_zone_is_lit_alone_and_everything_passes():
    fake = FakeOpenRgb()
    client = dt.OpenRgb(port=fake.port)
    assert client.version == 3  # what the test reads, though OpenRGB speaks 4
    # Hub: 2 zones; board: one zone with LEDs (lit whole); RAM: one zone; then no missing
    # devices, Fan Control yes, no LCD (OpenRGB lists the Link hub, so that isn't asked)
    ask = Answers("y", "y", "y", "y", "", "y", "n")
    said = []
    result = dt.run(client, ask, said.append, "red")
    client.close()
    assert result["passed"] is True and result["reasons"] == [] and result["notes"] == []
    assert [c["zone"] for c in result["checks"]] == ["QX fan 1", "Pump", None, None]
    assert result["devices"][0]["icue_link"] is True
    hub_fan = fake.updates[0]
    assert hub_fan[0] == 0 and hub_fan[1][:34] == [(255, 0, 0)] * 34 \
        and hub_fan[1][34:] == [(0, 0, 0)] * 24
    pump = fake.updates[1][1]
    assert pump[:34] == [(0, 0, 0)] * 34 and pump[34:] == [(255, 0, 0)] * 24
    assert fake.custom == [0, 0, 1, 2]
    assert "QX fan 1 (34)" in said[1]


def test_a_device_that_did_not_light_a_missing_one_or_no_icue_link_fails():
    fake = FakeOpenRgb(devices=DEVICES[1:])
    client = dt.OpenRgb(port=fake.port)
    # board: no; RAM: skip; missing: the case strip; iCUE Link yes, Fan Control no, LCD yes
    ask = Answers("n", "maybe", "s", "Case strip", "", "y", "n", "y")
    result = dt.run(client, ask, lambda _: None)
    client.close()
    assert result["passed"] is False
    assert result["reasons"] == [
        "ASUS ROG STRIX B650E didn't light up right", "Kingston Fury RAM wasn't checked",
        "OpenRGB doesn't list Case strip", "OpenRGB lists no Corsair iCUE Link device",
        "Fan Control can't drive the iCUE Link fans and pump, so iCUE is still needed for them"]
    assert "LCD" in result["notes"][0]
    # A word that isn't an answer is asked again
    assert sum("Kingston" in q for q in ask.asked) == 2


def test_a_link_device_openrgb_lists_always_brings_the_fan_control_question():
    fake = FakeOpenRgb(devices=DEVICES[:1])
    client = dt.OpenRgb(port=fake.port)
    ask = Answers("y", "y", "", "n", "n")  # both zones lit; Fan Control can't drive them
    result = dt.run(client, ask, lambda _: None)
    client.close()
    assert not any("Does the PC have Corsair iCUE Link" in q for q in ask.asked)
    assert result["has_icue_link"] is True and result["passed"] is False
    assert result["reasons"] == [
        "Fan Control can't drive the iCUE Link fans and pump, so iCUE is still needed for them"]


def test_lights_not_put_back_is_its_own_exit_status(tmp_path, monkeypatch, capsys):
    fake = FakeOpenRgb(devices=DEVICES[2:])
    answers = iter(["y", "", "n", "n"])
    monkeypatch.setattr("builtins.input", lambda q: next(answers))

    def refuse(host, port, name):
        raise actions.Failed("OpenRGB has no profile named 'normal'")
    monkeypatch.setattr(dt, "load_openrgb_profile", refuse)
    code = dt.main(["--port", str(fake.port), "--out", str(tmp_path / "r.json"), "--restore",
                    "normal"])
    assert code == 3 and json.loads((tmp_path / "r.json").read_text())["passed"] is True
    assert "Couldn't load 'normal' again" in capsys.readouterr().out


def test_a_fail_stays_a_fail_when_the_lights_are_not_put_back(tmp_path, monkeypatch):
    fake = FakeOpenRgb(devices=DEVICES[2:])
    answers = iter(["n", "", "n", "n"])
    monkeypatch.setattr("builtins.input", lambda q: next(answers))

    def refuse(host, port, name):
        raise actions.Failed("gone")
    monkeypatch.setattr(dt, "load_openrgb_profile", refuse)
    assert dt.main(["--port", str(fake.port), "--out", str(tmp_path / "r.json"), "--restore",
                    "normal"]) == 1


def test_a_run_cut_short_keeps_the_answers_so_far(tmp_path, monkeypatch, capsys):
    fake = FakeOpenRgb(devices=DEVICES)
    answers = iter(["y", "n"])

    def answer(question):
        try:
            return next(answers)
        except StopIteration:
            raise ConnectionResetError("OpenRGB went away") from None
    monkeypatch.setattr("builtins.input", answer)
    out = tmp_path / "r.json"
    assert dt.main(["--port", str(fake.port), "--out", str(out)]) == 2
    saved = json.loads(out.read_text())
    assert saved["passed"] is None and saved["incomplete"] is True
    assert [c["lit"] for c in saved["checks"]] == [True, False]
    assert "answers so far" in capsys.readouterr().out


def test_stopping_by_hand_keeps_the_answers_so_far(tmp_path, monkeypatch):
    fake = FakeOpenRgb(devices=DEVICES)
    answers = iter(["y"])

    def answer(question):
        try:
            return next(answers)
        except StopIteration:
            raise KeyboardInterrupt from None
    monkeypatch.setattr("builtins.input", answer)
    out = tmp_path / "r.json"
    assert dt.main(["--port", str(fake.port), "--out", str(out)]) == 130
    saved = json.loads(out.read_text())
    assert saved["incomplete"] is True and saved["error"] == "stopped by hand"
    assert [c["lit"] for c in saved["checks"]] == [True]


def test_nothing_to_put_back_when_openrgb_never_answered(tmp_path, capsys):
    closed = socket.create_server(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()
    dt.main(["--port", str(port), "--out", str(tmp_path / "r.json")])
    assert "usual profile" not in capsys.readouterr().out


def test_a_device_with_no_leds_is_not_lit_and_is_not_a_pass():
    fake = FakeOpenRgb(devices=[("Strip", "Generic", 4, [("Strip", 0)])])
    client = dt.OpenRgb(port=fake.port)
    result = dt.run(client, Answers("", "n", "n"), lambda _: None)
    client.close()
    assert fake.updates == [] and result["passed"] is False
    assert "size its zones" in result["reasons"][0]


def test_the_command_writes_the_result_and_puts_the_lights_back(tmp_path, monkeypatch, capsys):
    fake = FakeOpenRgb(devices=DEVICES[2:])
    loaded = []
    monkeypatch.setattr(dt, "load_openrgb_profile", lambda host, port, name: loaded.append(name))
    answers = iter(["y", "", "n", "n"])
    monkeypatch.setattr("builtins.input", lambda q: next(answers))
    out = tmp_path / "result.json"
    code = dt.main(["--port", str(fake.port), "--out", str(out), "--restore", "normal"])
    assert code == 0 and loaded == ["normal"]
    result = json.loads(out.read_text())
    assert result["passed"] is True and result["tested_at"]
    assert "PASS" in capsys.readouterr().out


def test_a_result_that_cannot_be_written_still_shows_the_summary(tmp_path, monkeypatch, capsys):
    fake = FakeOpenRgb(devices=DEVICES[2:])
    answers = iter(["y", "", "n", "n"])
    monkeypatch.setattr("builtins.input", lambda q: next(answers))
    out = tmp_path / "no-such-folder" / "r.json"
    assert dt.main(["--port", str(fake.port), "--out", str(out)]) == 2
    printed = capsys.readouterr().out
    assert "PASS" in printed and "couldn't be written" in printed


def test_the_result_goes_to_the_user_folder_by_default(tmp_path, monkeypatch):
    fake = FakeOpenRgb(devices=DEVICES[2:])
    answers = iter(["y", "", "n", "n"])
    monkeypatch.setattr("builtins.input", lambda q: next(answers))
    monkeypatch.setattr(dt.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.chdir(tmp_path / "..")
    assert dt.main(["--port", str(fake.port)]) == 0
    assert len(list(tmp_path.glob("openrgb-device-test-*.json"))) == 1


def test_an_openrgb_that_drops_the_connection_is_a_test_error(capsys):
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]

    def answer_short():  # a protocol answer cut to two bytes, then gone
        conn, _ = listener.accept()
        with conn:
            actions._read(conn, 16 + len(b"APEX device test\x00"))
            actions._read(conn, 20)
            conn.sendall(actions.MAGIC + struct.pack("<III", 0, actions.REQUEST_PROTOCOL_VERSION, 2)
                         + b"\x03\x00")
    threading.Thread(target=answer_short, daemon=True).start()
    assert dt.main(["--port", str(port), "--out", "unused.json"]) == 2
    assert "couldn't run" in capsys.readouterr().out
    listener.close()


def test_without_openrgb_the_command_says_so(tmp_path, capsys):
    closed = socket.create_server(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()
    assert dt.main(["--port", str(port), "--out", str(tmp_path / "r.json")]) == 2
    assert "SDK Server" in capsys.readouterr().out
    assert not (tmp_path / "r.json").exists()
