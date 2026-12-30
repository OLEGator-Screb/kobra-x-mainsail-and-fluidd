import asyncio
import base64
import shutil
import socket
import time

import aiohttp
import pytest

from kobra_x_mainsail_and_fluidd.config import PrinterConfig
from kobra_x_mainsail_and_fluidd.fake_printer import FakeKobraPrinter
from kobra_x_mainsail_and_fluidd.gcode import GcodeStore
from kobra_x_mainsail_and_fluidd.moonraker import MoonrakerServer
from kobra_x_mainsail_and_fluidd.printer import PrinterBridge

from test_gcode import sample_gcode


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.mark.asyncio
async def test_bridge_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("KOBRA_DATA_DIR", str(tmp_path / "share"))
    monkeypatch.setenv("KOBRA_CONFIG", str(tmp_path / "config.json"))
    fake = FakeKobraPrinter(http_port=0, mqtt_port=0)
    await fake.start()
    port = free_port()
    cfg = PrinterConfig(
        id="test-kobra",
        name="Test Kobra 4",
        ip="127.0.0.1",
        port=port,
        username="fake-user",
        password="fake-password",
        device_id="fake-printer",
        mode_id="20028",
        model="Anycubic Kobra 4",
        mqtt_port=fake.mqtt_port,
        http_port=fake.http_port,
        poll_interval=1.0,
    )
    store = GcodeStore(tmp_path / "gcodes")
    bridge = PrinterBridge(cfg, tmp_path, store)
    server = MoonrakerServer(bridge, port, None, tmp_path)
    bridge.on_state_changed = server.schedule_push
    bridge.start()
    await server.start()
    base = f"http://127.0.0.1:{port}"
    try:
        async with aiohttp.ClientSession() as s:
            # wait for MQTT connection and first info poll
            for _ in range(80):
                if bridge.client.connected and bridge.s.kobra_state != "offline":
                    break
                await asyncio.sleep(0.1)
            assert bridge.client.connected, bridge.s.connection_error

            async with s.get(base + "/server/info") as r:
                info = (await r.json())["result"]
                assert info["klippy_state"] == "ready"

            # websocket handshake + RPC
            async with s.ws_connect(base + "/websocket") as ws:
                m1 = await asyncio.wait_for(ws.receive_json(), 5)
                m2 = await asyncio.wait_for(ws.receive_json(), 5)
                assert m1["method"] == "notify_klippy_ready"
                assert m2["method"] == "notify_status_update"
                await ws.send_json(
                    {"jsonrpc": "2.0", "id": 1, "method": "printer.objects.list", "params": {}}
                )
                while True:
                    msg = await asyncio.wait_for(ws.receive_json(), 5)
                    if msg.get("id") == 1:
                        assert "print_stats" in msg["result"]["objects"]
                        break

                # upload gcode
                form = aiohttp.FormData()
                form.add_field("print", "false")
                form.add_field("path", "sub")
                form.add_field("root", "gcodes")
                form.add_field(
                    "file", sample_gcode(), filename="Test.gcode", content_type="application/octet-stream"
                )
                async with s.post(base + "/server/files/upload", data=form) as r:
                    assert r.status == 201
                    body = await r.json()
                    assert body["item"]["path"] == "sub/Test.gcode"
                    assert body["done"] is True

                async with s.get(base + "/server/files/list") as r:
                    files = (await r.json())["result"]
                    assert any(f["path"] == "sub/Test.gcode" for f in files)

                async with s.get(base + "/server/files/metadata", params={"filename": "sub/Test.gcode"}) as r:
                    meta = (await r.json())["result"]
                    assert meta["layer_count"] == 10
                    assert meta["thumbnails"]
                    rel = meta["thumbnails"][0]["relative_path"]
                    async with s.get(base + "/server/files/gcodes/" + rel) as t:
                        assert t.status == 200
                        assert (await t.read()).startswith(b"\x89PNG")

                # start print
                async with s.post(base + "/printer/print/start", json={"filename": "sub/Test.gcode"}) as r:
                    assert r.status == 200
                for _ in range(50):
                    async with s.get(base + "/printer/objects/query?print_stats&display_status") as r:
                        st = (await r.json())["result"]["status"]
                        if st["print_stats"]["state"] == "printing":
                            break
                    await asyncio.sleep(0.1)
                assert st["print_stats"]["state"] == "printing"
                assert st["print_stats"]["filename"] == "sub/Test.gcode"

                # gcode scripts: temp, fan, speed
                for script in (
                    "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=215",
                    "M106 S128",
                    "M220 S150",
                ):
                    async with s.post(base + "/printer/gcode/script", json={"script": script}) as r:
                        assert r.status == 200
                await asyncio.sleep(0.4)
                async with s.get(base + "/printer/objects/query?extruder&fan&gcode_move") as r:
                    st = (await r.json())["result"]["status"]
                    assert st["extruder"]["target"] == 215
                    assert abs(st["fan"]["speed"] - 128 / 255) < 0.01
                    assert st["gcode_move"]["speed_factor"] == 1.3

                # pause / resume / cancel
                async with s.post(base + "/printer/print/pause") as r:
                    assert r.status == 200
                for _ in range(30):
                    async with s.get(base + "/printer/objects/query?print_stats") as r:
                        if (await r.json())["result"]["status"]["print_stats"]["state"] == "paused":
                            break
                    await asyncio.sleep(0.1)
                assert bridge.s.print_state == "paused"

                async with s.post(base + "/printer/print/resume") as r:
                    assert r.status == 200
                for _ in range(30):
                    if bridge.s.print_state == "printing":
                        break
                    await asyncio.sleep(0.1)
                assert bridge.s.print_state == "printing"

                async with s.post(base + "/printer/print/cancel") as r:
                    assert r.status == 200
                for _ in range(30):
                    if bridge.s.print_state == "standby":
                        break
                    await asyncio.sleep(0.1)
                async with s.get(base + "/server/history/list?limit=5") as r:
                    jobs = (await r.json())["result"]["jobs"]
                    assert jobs and jobs[0]["status"] == "cancelled"

                # database persistence
                async with s.post(
                    base + "/server/database/item",
                    json={"namespace": "mainsail", "key": "k", "value": {"x": 1}},
                ) as r:
                    assert r.status == 200
                async with s.get(base + "/server/database/item?namespace=mainsail&key=k") as r:
                    assert (await r.json())["result"]["value"] == {"x": 1}

                # no UI installed -> landing page
                async with s.get(base + "/") as r:
                    assert r.status == 200
                    assert "Kobra X Mainsail and Fluidd" in await r.text()
    finally:
        await server.stop()
        await bridge.stop()
        await fake.stop()


@pytest.mark.asyncio
async def test_light_pin_and_camera(tmp_path, monkeypatch):
    monkeypatch.setenv("KOBRA_DATA_DIR", str(tmp_path / "share"))
    monkeypatch.setenv("KOBRA_CONFIG", str(tmp_path / "config.json"))
    fake = FakeKobraPrinter(http_port=0, mqtt_port=0)
    await fake.start()
    port = free_port()
    cfg = PrinterConfig(
        id="test-light",
        name="Test Light",
        ip="127.0.0.1",
        port=port,
        username="fake-user",
        password="fake-password",
        device_id="fake-printer",
        mode_id="20028",
        model="Anycubic Kobra 4",
        mqtt_port=fake.mqtt_port,
        http_port=fake.http_port,
        poll_interval=1.0,
    )
    store = GcodeStore(tmp_path / "gcodes")
    bridge = PrinterBridge(cfg, tmp_path, store)
    server = MoonrakerServer(bridge, port, None, tmp_path)
    bridge.on_state_changed = server.schedule_push
    bridge.start()
    await server.start()
    base = f"http://127.0.0.1:{port}"
    try:
        async with aiohttp.ClientSession() as s:
            for _ in range(80):
                if bridge.client.connected and bridge.s.light_on:
                    break
                await asyncio.sleep(0.1)
            assert bridge.client.connected
            # fake printer starts with its camera light on (brightness 80)
            for _ in range(20):
                async with s.get(base + "/printer/objects/query?output_pin%20kobra_light") as r:
                    st = (await r.json())["result"]["status"]
                    if st["output_pin kobra_light"]["value"] == 1.0:
                        break
                await asyncio.sleep(0.1)
            assert st["output_pin kobra_light"]["value"] == 1.0

            async with s.get(base + "/printer/objects/query?configfile") as r:
                settings = (await r.json())["result"]["status"]["configfile"]["settings"]
            pin_cfg = settings["output_pin kobra_light"]
            assert pin_cfg["pwm"] is False

            # Mainsail/Fluidd send SET_PIN PIN=kobra_light VALUE=0.00 / 1.00
            async with s.post(
                base + "/printer/gcode/script",
                json={"script": "SET_PIN PIN=kobra_light VALUE=0.00"},
            ) as r:
                assert r.status == 200
            for _ in range(20):
                if fake.light["status"] == 0:
                    break
                await asyncio.sleep(0.1)
            assert fake.light["status"] == 0
            async with s.get(base + "/printer/objects/query?output_pin%20kobra_light") as r:
                st = (await r.json())["result"]["status"]
            assert st["output_pin kobra_light"]["value"] == 0.0

            async with s.post(
                base + "/printer/gcode/script",
                json={"script": "SET_PIN PIN=kobra_light VALUE=1.00"},
            ) as r:
                assert r.status == 200
            for _ in range(20):
                if fake.light["status"] == 1:
                    break
                await asyncio.sleep(0.1)
            assert fake.light["status"] == 1
            async with s.get(base + "/printer/objects/query?output_pin%20kobra_light") as r:
                st = (await r.json())["result"]["status"]
            assert st["output_pin kobra_light"]["value"] == 1.0

            # webcam URLs must be absolute and use the request's origin/port
            async with s.get(base + "/server/webcams/list") as r:
                cam = (await r.json())["result"]["webcams"][0]
            assert cam["stream_url"] == base + "/camera/stream"
            assert cam["snapshot_url"] == base + "/camera/snapshot"

            if not shutil.which("ffmpeg"):
                pytest.skip("ffmpeg not installed")
            async with s.get(base + "/camera/snapshot") as r:
                assert r.status == 200
                assert (await r.read()).startswith(b"\xff\xd8")
            async with s.get(base + "/camera/stream") as r:
                assert r.status == 200
                assert "multipart/x-mixed-replace" in r.headers["Content-Type"]
                chunk = await asyncio.wait_for(r.content.read(2048), 15)
                assert b"--frame" in chunk
                assert b"\xff\xd8" in chunk
    finally:
        await server.stop()
        await bridge.stop()
        await fake.stop()
