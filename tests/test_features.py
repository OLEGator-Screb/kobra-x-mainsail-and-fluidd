import asyncio
import contextlib
import json
import os
import socket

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


@contextlib.asynccontextmanager
async def stack(
    tmp_path,
    monkeypatch,
    mode_id="20028",
    moonraker_conf=None,
    port=None,
    ui_ports=None,
    active_ui=None,
):
    monkeypatch.setenv("KOBRA_DATA_DIR", str(tmp_path / "share"))
    monkeypatch.setenv("KOBRA_CONFIG", str(tmp_path / "config.json"))
    fake = FakeKobraPrinter(http_port=0, mqtt_port=0, mode_id=mode_id)
    await fake.start()
    port = port or free_port()
    cfg = PrinterConfig(
        id="test-features",
        name="Test Features",
        ip="127.0.0.1",
        port=port,
        username="fake-user",
        password="fake-password",
        device_id="fake-printer",
        mode_id=mode_id,
        model="Anycubic Kobra 4",
        mqtt_port=fake.mqtt_port,
        http_port=fake.http_port,
        poll_interval=1.0,
        ui_ports=dict(ui_ports or {}),
    )
    if active_ui:
        from kobra_x_mainsail_and_fluidd.config import load_config, save_config

        initial = load_config()
        initial.ui = active_ui
        save_config(initial)
    store = GcodeStore(tmp_path / "gcodes")
    bridge = PrinterBridge(cfg, tmp_path, store)
    if moonraker_conf is not None:
        conf = tmp_path / "printers" / cfg.id / "moonraker.conf"
        conf.parent.mkdir(parents=True, exist_ok=True)
        conf.write_text(moonraker_conf, encoding="utf-8")
    server = MoonrakerServer(bridge, port, None, tmp_path)
    bridge.on_state_changed = server.schedule_push
    bridge.start()
    await server.start()
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            if (
                bridge.client.connected
                and bridge.s.features is not None
                and bridge.s.ams_slots
            ):
                break
            await asyncio.sleep(0.1)
        assert bridge.client.connected, bridge.s.connection_error
        yield fake, bridge, server, store, base
    finally:
        await server.stop()
        await bridge.stop()
        await fake.stop()


async def rpc(ws, req_id, method, params):
    await ws.send_json({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
    notes: list[str] = []
    while True:
        msg = await asyncio.wait_for(ws.receive_json(), 5)
        if msg.get("id") == req_id:
            return msg, notes
        if msg.get("method") == "notify_gcode_response":
            notes.append(str(msg["params"][0]))


async def drain_notes(ws, timeout=0.4):
    out: list[str] = []
    while True:
        try:
            msg = await asyncio.wait_for(ws.receive_json(), timeout)
        except asyncio.TimeoutError:
            return out
        if msg.get("method") == "notify_gcode_response":
            out.append(str(msg["params"][0]))


@pytest.mark.asyncio
async def test_pa_manual_vs_auto_and_no_fake_power(tmp_path, monkeypatch):
    async with stack(tmp_path, monkeypatch) as (fake, bridge, server, store, base):
        async with aiohttp.ClientSession() as s:
            async with s.get(base + "/kobra-x-mainsail-and-fluidd/print-options") as r:
                data = (await r.json())["result"]
            assert data["pa"]["mode"] == "auto"
            assert data["pa"]["value"] is None

            # G-code PA is automatic, never a manual value.
            store.save("WithPA.gcode", sample_gcode() + b"; pressure_advance = 0.036\n")
            bridge._apply_gcode_pressure_advance("WithPA.gcode")
            assert bridge.s.pressure_advance_mode == "auto"
            assert bridge.s.pressure_advance is None
            assert bridge.s.pressure_advance_auto_value == 0.036

            # Mainsail/Fluidd set PA with SET_PRESSURE_ADVANCE -> manual.
            async with s.post(
                base + "/printer/gcode/script",
                json={"script": "SET_PRESSURE_ADVANCE ADVANCE=0.045"},
            ) as r:
                assert r.status == 200
            async with s.get(base + "/printer/objects/query?extruder") as r:
                ext = (await r.json())["result"]["status"]["extruder"]
            assert ext["pressure_advance"] == 0.045
            assert ext["smooth_time"] == pytest.approx(0.04)
            async with s.get(base + "/kobra-x-mainsail-and-fluidd/print-options") as r:
                data = (await r.json())["result"]
            assert data["pa"]["mode"] == "manual"
            assert data["pa"]["value"] == 0.045

            # The built-in Macros panel has a KOBRA_PA_AUTO button to return
            # to Auto without the custom overlay.
            async with s.post(
                base + "/printer/gcode/script",
                json={"script": "KOBRA_PA_AUTO"},
            ) as r:
                assert r.status == 200
            async with s.get(base + "/kobra-x-mainsail-and-fluidd/print-options") as r:
                data = (await r.json())["result"]
            assert data["pa"]["mode"] == "auto"
            assert data["pa"]["value"] is None
            async with s.get(base + "/printer/objects/query?extruder") as r:
                ext = (await r.json())["result"]["status"]["extruder"]
            assert "pressure_advance" not in ext

            # Mainsail's own Pressure Advance panel sends EXTRUDER=... too.
            async with s.post(
                base + "/printer/gcode/script",
                json={"script": "SET_PRESSURE_ADVANCE EXTRUDER=extruder ADVANCE=0.05"},
            ) as r:
                assert r.status == 200
            async with s.get(base + "/kobra-x-mainsail-and-fluidd/print-options") as r:
                data = (await r.json())["result"]
            assert data["pa"]["mode"] == "manual"
            assert data["pa"]["value"] == 0.05

            # The HTTP API can still clear manual PA for automation.
            async with s.post(base + "/kobra-x-mainsail-and-fluidd/print-options", json={"pa": {"clear": True}}) as r:
                data = (await r.json())["result"]
            assert data["pa"]["mode"] == "auto"
            assert data["pa"]["value"] is None
            async with s.get(base + "/printer/objects/query?extruder") as r:
                ext = (await r.json())["result"]["status"]["extruder"]
            assert "pressure_advance" not in ext

            # Calibration controls are native gcode_macro buttons (Macros panel);
            # only the light stays a regular output_pin switch.
            async with s.get(base + "/printer/objects/query?configfile") as r:
                cfg = (await r.json())["result"]["status"]["configfile"]["settings"]
            assert cfg["output_pin kobra_light"]["pwm"] is False
            for dead in (
                "output_pin kobra_bed_mesh",
                "output_pin kobra_calibrate_pa",
                "output_pin kobra_menu_mode",
            ):
                assert dead not in cfg
            assert "gcode_macro kobra_bed_mesh" in cfg
            assert "gcode_macro kobra_calibrate_pa" in cfg
            assert "gcode_macro kobra_menu_mode" in cfg
            assert "gcode_macro kobra_pa_auto" in cfg
            assert "gcode_macro kobra_ai_detect" not in cfg
            assert "Toggle" in cfg["gcode_macro kobra_bed_mesh"]["description"]
            # Template exposes a VALUE param (0/1) so the UI shows the arrow.
            assert "params.VALUE|default(1)" in cfg["gcode_macro kobra_bed_mesh"]["gcode"]
            assert "params.VALUE|default(0)" in cfg["gcode_macro kobra_shapers"]["gcode"]
            assert "params.VALUE|default(0)" in cfg["gcode_macro kobra_menu_mode"]["gcode"]
            async with s.get(base + "/printer/objects/query?gcode") as r:
                cmds = (await r.json())["result"]["status"]["gcode"]["commands"]
            assert "KOBRA_BED_MESH" in cmds
            assert "KOBRA_MENU_MODE" in cmds
            assert "KOBRA_PA_AUTO" in cmds

            # Running the macro button toggles the stored option for next print.
            async with s.post(
                base + "/printer/gcode/script",
                json={"script": "KOBRA_CALIBRATE_PA"},
            ) as r:
                assert r.status == 200
            async with s.get(base + "/kobra-x-mainsail-and-fluidd/print-options") as r:
                data = (await r.json())["result"]
            assert data["toggles"]["flow_calibration"] is False
            async with s.post(
                base + "/printer/gcode/script",
                json={"script": "KOBRA_CALIBRATE_PA ENABLE=1"},
            ) as r:
                assert r.status == 200
            async with s.get(base + "/kobra-x-mainsail-and-fluidd/print-options") as r:
                data = (await r.json())["result"]
            assert data["toggles"]["flow_calibration"] is True
            async with s.post(
                base + "/printer/gcode/script",
                json={"script": "KOBRA_TIMELAPSE VALUE=1"},
            ) as r:
                assert r.status == 200
            async with s.get(base + "/kobra-x-mainsail-and-fluidd/print-options") as r:
                data = (await r.json())["result"]
            assert data["toggles"]["timelapse"] is True
            async with s.post(
                base + "/printer/gcode/script",
                json={"script": "KOBRA_TIMELAPSE VALUE=0"},
            ) as r:
                assert r.status == 200
            async with s.get(base + "/kobra-x-mainsail-and-fluidd/print-options") as r:
                data = (await r.json())["result"]
            assert data["toggles"]["timelapse"] is False
            async with s.post(
                base + "/printer/gcode/script",
                json={"script": "KOBRA_MENU_MODE VALUE=1"},
            ) as r:
                assert r.status == 200
            async with s.get(base + "/kobra-x-mainsail-and-fluidd/print-options") as r:
                data = (await r.json())["result"]
            assert data["mode"] == "menu"
            async with s.post(
                base + "/printer/gcode/script",
                json={"script": "KOBRA_MENU_MODE VALUE=0"},
            ) as r:
                assert r.status == 200
            async with s.get(base + "/kobra-x-mainsail-and-fluidd/print-options") as r:
                data = (await r.json())["result"]
            assert data["mode"] == "auto"

            # Heating without reported duty must not invent power/PID values.
            await asyncio.sleep(1.3)
            async with s.get(
                base + "/printer/objects/query?extruder&heater_bed"
            ) as r:
                st = (await r.json())["result"]["status"]
            assert "power" not in st["extruder"]
            assert "power" not in st["heater_bed"]
            async with s.post(base + "/printer/gcode/script", json={"script": "M104 S220"}) as r:
                assert r.status == 200
            await asyncio.sleep(0.4)
            async with s.get(base + "/printer/objects/query?extruder") as r:
                st = (await r.json())["result"]["status"]
            assert "power" not in st["extruder"]
            ts = bridge.temperature_store()
            assert "powers" not in ts["extruder"]
            assert "powers" not in ts["heater_bed"]


@pytest.mark.asyncio
async def test_printer_files_and_print_options(tmp_path, monkeypatch):
    async with stack(tmp_path, monkeypatch) as (fake, bridge, server, store, base):
        store.save("Local.gcode", sample_gcode())
        ua = {"User-Agent": "Mozilla/5.0 Chrome/120.0"}
        async with aiohttp.ClientSession() as s:
            # Non-browser clients (e.g. OrcaSlicer) always use saved toggles.
            async with s.post(
                base + "/kobra-x-mainsail-and-fluidd/print-options",
                json={"toggles": {"flow_calibration": False}},
            ) as r:
                assert r.status == 200
            async with s.post(
                base + "/printer/print/start", json={"filename": "Local.gcode"}
            ) as r:
                assert r.status == 200
            assert fake.start_payloads[-1]["task_settings"]["auto_leveling"] == 1
            assert fake.start_payloads[-1]["task_settings"]["vibration_compensation"] == 0
            assert fake.start_payloads[-1]["task_settings"]["flow_calibration"] == 0
            async with s.post(base + "/printer/print/cancel") as r:
                assert r.status == 200
            for _ in range(30):
                if not fake.printing:
                    break
                await asyncio.sleep(0.1)

            async with s.ws_connect(base + "/websocket", headers=ua) as ws:
                # The first metadata request waits for the printer's fileDetails
                # response so the preview is present without a second reload.
                msg, _ = await rpc(
                    ws,
                    100,
                    "server.files.metadata",
                    {"filename": "printer/test_model/Benchy.gcode"},
                )
                assert msg["result"]["thumbnails"], "first metadata must have preview"
                assert any(t["width"] == 48 for t in msg["result"]["thumbnails"])
                # Root directory contains the virtual printer storage folder.
                msg, _ = await rpc(
                    ws, 1, "server.files.get_directory", {"path": "gcodes"}
                )
                dirs = {d["dirname"] for d in msg["result"]["dirs"]}
                assert "printer" in dirs
                msg, _ = await rpc(
                    ws, 2, "server.files.get_directory", {"path": "gcodes/printer"}
                )
                assert any(d["dirname"] == "test_model" for d in msg["result"]["dirs"])
                msg, _ = await rpc(
                    ws,
                    3,
                    "server.files.get_directory",
                    {"path": "gcodes/printer/test_model", "extended": True},
                )
                benchy = next(
                    f for f in msg["result"]["files"] if f["filename"] == "Benchy.gcode"
                )
                assert benchy["thumbnails"], "extended directory must inline thumbnails"
                rel_thumb = benchy["thumbnails"][0]["relative_path"]
                assert rel_thumb.startswith(".thumbs/")
                # Mainsail/Fluidd request the thumbnail under the file's folder.
                async with s.get(
                    base
                    + "/server/files/gcodes/printer/test_model/"
                    + rel_thumb
                    + "?timestamp=1"
                ) as r:
                    assert r.status == 200
                    assert r.headers["Content-Type"] == "image/png"
                    assert (await r.read()).startswith(b"\x89PNG")
                msg, _ = await rpc(
                    ws,
                    4,
                    "server.files.metadata",
                    {"filename": "printer/test_model/Benchy.gcode"},
                )
                assert msg["result"]["filename"] == "printer/test_model/Benchy.gcode"
                assert msg["result"]["size"] > 0
                assert msg["result"]["thumbnails"][0]["relative_path"] == rel_thumb

                # Local files in subfolders expose inline metadata and thumbs too.
                store.save("sub/Local.gcode", sample_gcode())
                msg, _ = await rpc(
                    ws,
                    41,
                    "server.files.get_directory",
                    {"path": "gcodes/sub", "extended": True},
                )
                local = next(
                    f for f in msg["result"]["files"] if f["filename"] == "Local.gcode"
                )
                assert local["thumbnails"][0]["relative_path"].startswith(".thumbs/")
                assert local["estimated_time"] == 3723
                async with s.get(
                    base
                    + "/server/files/gcodes/sub/"
                    + local["thumbnails"][0]["relative_path"]
                    + "?timestamp=1"
                ) as r:
                    assert r.status == 200
                    assert (await r.read()).startswith(b"\x89PNG")

                # Start a printer-resident file: no upload, filepath is used.
                msg, _ = await rpc(
                    ws,
                    5,
                    "printer.print.start",
                    {"filename": "printer/test_model/Benchy.gcode"},
                )
                assert msg["result"] == "ok"
                payload = fake.start_payloads[-1]
                assert payload["filename"] == "Benchy.gcode"
                # filepath is the folder holding the file; firmware joins
                # filepath + filename, so "/name" made it look for /name/name.
                assert payload["filepath"] == "/test_model"
                assert payload["url"] == ""
                assert payload["md5"] == ""
                async with s.post(base + "/printer/print/cancel") as r:
                    assert r.status == 200
                for _ in range(30):
                    if not fake.printing:
                        break
                    await asyncio.sleep(0.1)

                # Delete a printer file.
                msg, _ = await rpc(
                    ws,
                    6,
                    "server.files.delete_file",
                    {"path": "printer/test_model/Benchy.gcode"},
                )
                assert msg["result"]["action"] == "delete_file"
                assert "test_model/Benchy.gcode" not in fake.printer_storage

                # Menu mode: browser start shows the native prompt dialog.
                async with s.post(
                    base + "/kobra-x-mainsail-and-fluidd/print-options", json={"mode": "menu"}
                ) as r:
                    assert r.status == 200
                before = len(fake.start_payloads)
                msg, notes = await rpc(
                    ws, 7, "printer.print.start", {"filename": "Local.gcode"}
                )
                assert msg["result"] == "ok"
                notes += await drain_notes(ws)
                prompt = [n for n in notes if n.startswith("// action:prompt_")]
                assert prompt and prompt[0].startswith("// action:prompt_begin")
                assert prompt[-1] == "// action:prompt_show"
                assert any("Bed Mesh: ON" in p for p in prompt)
                assert any("Calibrate PA: off" in p for p in prompt)
                assert any("PA: Auto" in p for p in prompt)
                assert any("Start|KOBRA_PRINT_CONFIRM|primary" in p for p in prompt)
                assert len(fake.start_payloads) == before

                # Toggle Timelapse in the dialog and confirm.
                msg, notes = await rpc(
                    ws,
                    8,
                    "printer.gcode.script",
                    {"script": "KOBRA_PRINT_OPTION OPTION=timelapse"},
                )
                assert msg["result"] == "ok"
                notes += await drain_notes(ws)
                assert any("Timelapse: ON" in n for n in notes)
                msg, notes = await rpc(
                    ws,
                    9,
                    "printer.gcode.script",
                    {"script": "KOBRA_PRINT_CONFIRM"},
                )
                assert msg["result"] == "ok"
                notes += await drain_notes(ws)
                assert any(n == "// action:prompt_end" for n in notes)
                assert len(fake.start_payloads) == before + 1
                ts = fake.start_payloads[-1]["task_settings"]
                assert ts["timelapse"]["status"] == 1
                assert ts["auto_leveling"] == 1
                assert ts["flow_calibration"] == 0
                assert ts["vibration_compensation"] == 0


@pytest.mark.asyncio
async def test_menu_upload_and_print_and_mmu(tmp_path, monkeypatch):
    async with stack(tmp_path, monkeypatch) as (fake, bridge, server, store, base):
        ua = {"User-Agent": "Mozilla/5.0 Chrome/120.0"}
        async with aiohttp.ClientSession() as s:
            async with s.post(
                base + "/kobra-x-mainsail-and-fluidd/print-options", json={"mode": "menu"}
            ) as r:
                assert r.status == 200
            # Browser upload-and-print is held until the prompt is confirmed.
            form = aiohttp.FormData()
            form.add_field("print", "true")
            form.add_field("root", "gcodes")
            form.add_field(
                "file", sample_gcode(), filename="Upload.gcode", content_type="application/octet-stream"
            )
            async with s.post(base + "/server/files/upload", data=form, headers=ua) as r:
                assert r.status == 201
            await asyncio.sleep(0.2)
            assert not fake.start_payloads
            assert bridge._pending_print is not None
            bridge.feed_ack_delay = 0.05
            # Cancel the prompt through the same command the UI sends.
            async with s.post(
                base + "/printer/gcode/script",
                json={"script": 'RESPOND type="command" msg="action:prompt_end"'},
            ) as r:
                assert r.status == 200
            assert bridge._pending_print is None
            assert not fake.start_payloads

            # MMU commands map to feedFilament (load=1, unload=2, ack=3).
            fake.feed_requests.clear()
            async with s.post(
                base + "/printer/gcode/script", json={"script": "MMU_PRELOAD GATE=1"}
            ) as r:
                assert r.status == 200
            for _ in range(20):
                if fake.feed_requests:
                    break
                await asyncio.sleep(0.1)
            assert fake.feed_requests, "feedFilament was not sent"
            req = fake.feed_requests[-1]
            box = req["multi_color_box"][0]
            assert box["id"] in (-1, 0)
            assert box["feed_status"] == {"slot_index": 1, "type": 1}

            # Real feed completion (current_status 10) is acknowledged with type 3.
            fake.feed_requests.clear()
            bridge._on_multi_color_box(
                {
                    "state": "done",
                    "data": {
                        "multi_color_box": [
                            {
                                "id": 0,
                                "slots": fake.boxes[1]["slots"],
                                "loaded_slot": 1,
                                "feed_status": {
                                    "slot_index": 1,
                                    "type": 1,
                                    "current_status": 10,
                                },
                            }
                        ]
                    },
                }
            )
            for _ in range(20):
                if fake.feed_requests:
                    break
                await asyncio.sleep(0.1)
            assert fake.feed_requests, "type 3 acknowledgement was not sent"
            ack = fake.feed_requests[-1]["multi_color_box"][0]["feed_status"]
            assert ack == {"slot_index": 1, "type": 3}


@pytest.mark.asyncio
async def test_mmu_gate_map_edits(tmp_path, monkeypatch):
    async with stack(tmp_path, monkeypatch) as (fake, bridge, server, store, base):
        async with aiohttp.ClientSession() as s:
            async def gcode(script):
                async with s.post(base + "/printer/gcode/script", json={"script": script}) as r:
                    assert r.status == 200

            async def mmu():
                async with s.get(base + "/printer/objects/query?mmu") as r:
                    return (await r.json())["result"]["status"]["mmu"]

            before = await mmu()
            assert before["gate_material"][0] == "PLA"
            assert before["gate_color"][0] == "141414"
            assert before["gate_filament_name"][0] == "Slot 1"
            assert before["gate_temperature"][0] == 210
            assert before["gate_speed_override"][0] == 100
            assert before["gate_spool_id"][0] == -1

            # Mainsail sends per-field MMU_GATE_MAP GATE=n KEY=value (debounced).
            await gcode(
                'MMU_GATE_MAP GATE=0 MATERIAL="PETG" COLOR="FF0080" '
                'NAME="My Reel" TEMP=235 SPEED=110 QUIET=1'
            )
            edited = await mmu()
            assert edited["gate_material"][0] == "PETG"
            assert edited["gate_color"][0] == "FF0080"
            assert edited["gate_filament_name"][0] == "My Reel"
            assert edited["gate_temperature"][0] == 235
            assert edited["gate_speed_override"][0] == 110

            # The material/color edit is also pushed to the printer via setInfo.
            for _ in range(30):
                if fake.boxes[0]["slots"][0]["type"] == "PETG":
                    break
                await asyncio.sleep(0.1)
            assert fake.boxes[0]["slots"][0]["type"] == "PETG"
            assert fake.boxes[0]["slots"][0]["color"] == [255, 0, 128]

            # Poll reports must not wipe the local overrides (name/temp/speed).
            await asyncio.sleep(2.2)
            after_poll = await mmu()
            assert after_poll["gate_filament_name"][0] == "My Reel"
            assert after_poll["gate_temperature"][0] == 235
            assert after_poll["gate_speed_override"][0] == 110

            # Fluidd sends the whole map as a Python/Jinja-like dict literal and
            # uses 8-digit hex colors (RRGGBBAA).
            await gcode(
                'MMU_GATE_MAP MAP="{1: {\'status\': 1, \'spool_id\': 4, '
                '\'material\': \'ABS\', \'color\': \'00FF00FF\', \'name\': \'Reel 2\', '
                '\'temp\': 250, \'speed_override\': 90}}" QUIET=1'
            )
            mapped = await mmu()
            assert mapped["gate_material"][1] == "ABS"
            assert mapped["gate_color"][1] == "00FF00"
            assert mapped["gate_filament_name"][1] == "Reel 2"
            assert mapped["gate_temperature"][1] == 250
            assert mapped["gate_speed_override"][1] == 90
            assert mapped["gate_spool_id"][1] == 4
            # Other gates keep their earlier override.
            assert mapped["gate_material"][0] == "PETG"
            assert mapped["gate_filament_name"][0] == "My Reel"

            # Availability toggle on an empty gate (Mainsail AVAILABLE=0|1) makes
            # it usable for the print mapping.
            await gcode(
                'MMU_GATE_MAP GATE=2 AVAILABLE=1 MATERIAL="PLA" COLOR="ABCDEF" QUIET=1'
            )
            avail = await mmu()
            assert avail["gate_status"][2] == 1
            assert avail["gate_material"][2] == "PLA"
            assert avail["gate_color"][2] == "ABCDEF"

            saved = (tmp_path / "gate-map-test-features.json").read_text()
            assert '"My Reel"' in saved
            restored = PrinterBridge(bridge.config, tmp_path, store)
            assert restored._gate_edits[0]["material"] == "PETG"
            assert restored._gate_edits[1]["name"] == "Reel 2"

            # RESET=1 drops local overrides back to what the printer reports.
            await gcode("MMU_GATE_MAP RESET=1")
            await asyncio.sleep(0.2)
            reset = await mmu()
            assert reset["gate_filament_name"][0] == "Slot 1"
            assert reset["gate_temperature"][0] == 210
            assert reset["gate_speed_override"][0] == 100
            assert reset["gate_spool_id"][1] == -1
            assert reset["gate_status"][2] == 0
            assert reset["gate_material"][2] == ""


@pytest.mark.asyncio
async def test_pause_cancel_exclude_objects_and_emergency_stop(tmp_path, monkeypatch):
    async with stack(tmp_path, monkeypatch) as (fake, bridge, server, store, base):
        objects_gcode = (
            b"EXCLUDE_OBJECT_DEFINE NAME=PartA CENTER=10,10 POLYGON=[[0,0],[20,0],[20,20]]\n"
            b"EXCLUDE_OBJECT_DEFINE NAME=PartB CENTER=50,50 POLYGON=[[40,40],[60,40],[60,60]]\n"
            + sample_gcode()
        )
        store.save("Objects.gcode", objects_gcode)
        async with aiohttp.ClientSession() as s:
            async def gcode(script):
                async with s.post(base + "/printer/gcode/script", json={"script": script}) as r:
                    assert r.status == 200, await r.text()

            async def query(keys: str):
                async with s.get(base + "/printer/objects/query?" + keys) as r:
                    assert r.status == 200
                    return (await r.json())["result"]["status"]

            async with s.post(base + "/printer/print/start", json={"filename": "Objects.gcode"}) as r:
                assert r.status == 200, await r.text()
            for _ in range(40):
                if bridge.s.print_state == "printing":
                    break
                await asyncio.sleep(0.05)
            assert bridge.s.print_state == "printing"

            # getSliceParam pushes state "done"; it must not overwrite the job state
            # or stop the print/query polling.
            before = (bridge.s.print_state, bridge.s.kobra_state)
            bridge._on_print(
                {
                    "type": "print",
                    "action": "getSliceParam",
                    "state": "done",
                    "code": 200,
                    "msg": "done",
                    "data": {"ams_settings": {"use_ams": True}},
                }
            )
            assert (bridge.s.print_state, bridge.s.kobra_state) == before

            # A command answer with state "done" is an ACK, not a job state.
            bridge._on_print(
                {"type": "print", "action": "pause", "state": "done", "code": 200, "data": {}}
            )
            assert (bridge.s.print_state, bridge.s.kobra_state) == before

            # Exclude objects are exposed in Klipper's exclude_object object.
            ex = (await query("exclude_object"))["exclude_object"]
            for name in ("ObjA", "ObjB", "PartA", "PartB"):
                assert name in [o["name"] for o in ex["objects"]]
            assert ex["excluded_objects"] == []

            # Fluidd upper-cases names; resolve against the file's real names.
            await gcode("EXCLUDE_OBJECT NAME=PARTA")
            assert fake.skipped == ["PartA"]
            ex = (await query("exclude_object"))["exclude_object"]
            assert ex["excluded_objects"] == ["PartA"]

            # A partial/empty skip report during a print must not un-exclude it.
            bridge._on_skip({"state": "done", "data": {"objects_skip_parts": []}})
            assert bridge.s.skipped_objects == ["PartA"]
            await gcode("EXCLUDE_OBJECT NAME=PartB")
            assert fake.skipped == ["PartA", "PartB"]
            ex = (await query("exclude_object"))["exclude_object"]
            assert ex["excluded_objects"] == ["PartA", "PartB"]
            await gcode("EXCLUDE_OBJECT_RESET")
            assert bridge.s.skipped_objects == []

            # Pause / resume / cancel through Moonraker's HTTP API.
            async with s.post(base + "/printer/print/pause") as r:
                assert r.status == 200, await r.text()
            for _ in range(40):
                if bridge.s.print_state == "paused":
                    break
                await asyncio.sleep(0.05)
            assert bridge.s.print_state == "paused"
            async with s.post(base + "/printer/print/resume") as r:
                assert r.status == 200, await r.text()
            for _ in range(40):
                if bridge.s.print_state == "printing":
                    break
                await asyncio.sleep(0.05)
            assert bridge.s.print_state == "printing"
            async with s.post(base + "/printer/print/cancel") as r:
                assert r.status == 200, await r.text()
            for _ in range(60):
                if not fake.printing and bridge.s.print_state == "standby":
                    break
                await asyncio.sleep(0.05)
            assert not fake.printing
            assert bridge.s.print_state == "standby"

            # Emergency stop actually stops the print, cuts targets and disables
            # steppers instead of being a no-op RPC stub.
            async with s.post(base + "/printer/print/start", json={"filename": "Objects.gcode"}) as r:
                assert r.status == 200, await r.text()
            for _ in range(40):
                if bridge.s.print_state == "printing":
                    break
                await asyncio.sleep(0.05)
            assert fake.printing
            async with s.post(base + "/printer/emergency_stop") as r:
                assert r.status == 200, await r.text()
            for _ in range(60):
                if not fake.printing and bridge.s.print_state == "standby":
                    break
                await asyncio.sleep(0.05)
            assert not fake.printing
            assert fake.temp["target_nozzle_temp"] == 0
            assert fake.temp["target_hotbed_temp"] == 0
            assert fake.fan == 0
            assert bridge.s.nozzle_target == 0
            assert bridge.s.bed_target == 0

            # Same RPC path Mainsail/Fluidd use over the websocket.
            async with s.ws_connect(base + "/websocket") as ws:
                await ws.receive_json()
                await ws.receive_json()
                await ws.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "printer.emergency_stop",
                        "params": {},
                    }
                )
                while True:
                    msg = await asyncio.wait_for(ws.receive_json(), 5)
                    if msg.get("id") == 1:
                        assert msg.get("result") == "ok"
                        break


@pytest.mark.asyncio
async def test_websocket_binary_json_and_announcements_feed(tmp_path, monkeypatch):
    async with stack(tmp_path, monkeypatch) as (fake, bridge, server, store, base):
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(base.replace("http://", "ws://") + "/websocket") as ws:
                await asyncio.sleep(0.2)
                while True:
                    try:
                        await asyncio.wait_for(ws.receive(), 0.1)
                    except asyncio.TimeoutError:
                        break
                # Upstream moonraker-telegram-bot sends JSON-RPC payloads as binary frames.
                await ws.send_bytes(
                    json.dumps({"jsonrpc": "2.0", "id": 7, "method": "printer.info"}).encode()
                )
                while True:
                    msg = await asyncio.wait_for(ws.receive(), 2)
                    assert msg.type == aiohttp.WSMsgType.TEXT
                    data = json.loads(msg.data)
                    if data.get("id") == 7:
                        assert data["result"]["state"] == "ready"
                        break
                await ws.send_bytes(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 8,
                            "method": "printer.objects.subscribe",
                            "params": {
                                "objects": {
                                    "print_stats": None,
                                    "virtual_sdcard": ["progress"],
                                }
                            },
                        }
                    ).encode()
                )
                while True:
                    msg = await asyncio.wait_for(ws.receive(), 2)
                    data = json.loads(msg.data)
                    if data.get("id") == 8:
                        assert set(data["result"]["status"]) == {
                            "print_stats",
                            "virtual_sdcard",
                        }
                        break
            async with s.post(
                base + "/server/announcements/feed?name=moonraker-telegram-bot"
            ) as r:
                assert r.status == 200
                assert (await r.json())["result"]["name"] == "moonraker-telegram-bot"


@pytest.mark.asyncio
async def test_print_start_requires_real_confirmation(tmp_path, monkeypatch):
    async with stack(tmp_path, monkeypatch) as (fake, bridge, server, store, base):
        store.save("Local.gcode", sample_gcode())
        bridge.client.start_timeout = 0.4
        bridge.client.start_watch = 0.4
        async with aiohttp.ClientSession() as s:
            # Non-browser upload-and-print (OrcaSlicer): filepath is "/" and
            # the printer's own copy is used instead of a /serve URL.
            form = aiohttp.FormData()
            form.add_field("print", "true")
            form.add_field("path", "")
            form.add_field("root", "gcodes")
            form.add_field(
                "file", sample_gcode(), filename="Orca.gcode", content_type="application/octet-stream"
            )
            async with s.post(base + "/server/files/upload", data=form) as r:
                assert r.status == 201, await r.text()
            payload = fake.start_payloads[-1]
            assert payload["filename"] == "Orca.gcode"
            assert payload["filepath"] == "/"
            assert payload["url"] == ""
            assert payload["md5"] == ""
            assert payload["filesize"] > 0
            assert fake.printing
            assert bridge.s.print_state == "printing"
            async with s.post(base + "/printer/print/cancel") as r:
                assert r.status == 200
            for _ in range(60):
                if not fake.printing and bridge.s.print_state == "standby":
                    break
                await asyncio.sleep(0.05)
            assert bridge.s.print_state == "standby"

            # ACK without a print/report is not success.
            fake.start_mode = "ack_only"
            async with s.post(
                base + "/printer/print/start", json={"filename": "Local.gcode"}
            ) as r:
                assert r.status == 400, await r.text()
                assert "no result" in (await r.text()).lower()
            assert not fake.printing
            assert bridge.s.print_state == "standby"
            assert bridge.jobs.active_job() is None

            # Firmware 2.0.2.8 reports checking/printing then ends a task it
            # cannot start with stop/stoped code 10111.
            fake.start_mode = "self_stop"
            async with s.post(
                base + "/printer/print/start", json={"filename": "Local.gcode"}
            ) as r:
                assert r.status == 400, await r.text()
                assert "10111" in (await r.text())
            assert bridge.s.print_state == "standby"
            assert bridge.jobs.active_job() is None

            # A failed report is an error, not success.
            fake.start_mode = "refused"
            async with s.post(
                base + "/printer/print/start", json={"filename": "Local.gcode"}
            ) as r:
                assert r.status == 400, await r.text()
                assert "10111" in (await r.text())
            fake.start_mode = None
            assert not fake.printing
            assert bridge.s.print_state == "standby"
            assert bridge.jobs.active_job() is None


@pytest.mark.asyncio
async def test_original_ui_served_without_injected_overlay(tmp_path, monkeypatch):
    async with stack(tmp_path, monkeypatch) as (fake, bridge, server, store, base):
        ui_root = tmp_path / "ui"
        ui_root.mkdir()
        html = (
            "<!doctype html><html><head><title>Mainsail</title></head>"
            "<body>Mainsail</body></html>"
        )
        (ui_root / "index.html").write_text(html, encoding="utf-8")
        server.ui_root = ui_root
        async with aiohttp.ClientSession() as s:
            async with s.get(base + "/") as r:
                assert r.status == 200
                body = await r.text()
            assert body == html
            assert "kobra-x-mainsail-and-fluidd/ui.js" not in body
            for path in ("/kobra-x-mainsail-and-fluidd/ui.js", "/kobra-x-mainsail-and-fluidd/ui.css"):
                async with s.get(base + path) as r:
                    assert r.status == 404


@pytest.mark.asyncio
async def test_printer_cfg_limits_enforced(tmp_path, monkeypatch):
    async with stack(tmp_path, monkeypatch) as (fake, bridge, server, store, base):
        cfg_path = bridge._printer_cfg_path
        assert cfg_path == tmp_path / "printers" / "test-features" / "printer.cfg"
        assert cfg_path.is_file()
        text = cfg_path.read_text(encoding="utf-8")
        # Kobra 4 (modeId 20028): 260x260x260, 300C nozzle, 100C bed.
        assert "position_max: 260" in text
        assert "max_temp: 300" in text
        assert "max_temp: 100" in text

        async with aiohttp.ClientSession() as s:
            async with s.get(base + "/printer/objects/query?configfile") as r:
                cfg = (await r.json())["result"]["status"]["configfile"]["settings"]
            assert cfg["stepper_x"]["position_max"] == "260"
            assert cfg["extruder"]["max_temp"] == "300"
            assert cfg["heater_bed"]["max_temp"] == "100"

            # printer.cfg is readable through Moonraker's config file endpoint.
            async with s.get(base + "/server/files/config/printer.cfg") as r:
                assert r.status == 200
                assert "position_max: 260" in await r.text()
            listing = await server._files_get_directory({"root": "config"})
            assert [f["filename"] for f in listing["files"]] == ["printer.cfg", "moonraker.conf"]

            # Edit the file: values take effect without restarting the bridge.
            cfg_path.write_text(
                text.replace("position_max: 260", "position_max: 200")
                .replace("max_temp: 300", "max_temp: 240")
                .replace("max_temp: 100", "max_temp: 70"),
                encoding="utf-8",
            )
            import os

            st = cfg_path.stat()
            os.utime(cfg_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

            # Moving requires homing first.
            async with s.post(
                base + "/printer/gcode/script", json={"script": "G1 X10"}
            ) as r:
                assert r.status == 400
                assert "home" in (await r.text()).lower()
            async with s.post(base + "/printer/gcode/script", json={"script": "G28"}) as r:
                assert r.status == 200

            async with s.get(base + "/printer/objects/query?configfile") as r:
                cfg = (await r.json())["result"]["status"]["configfile"]["settings"]
            assert cfg["stepper_x"]["position_max"] == "200"
            assert cfg["extruder"]["max_temp"] == "240"
            assert cfg["heater_bed"]["max_temp"] == "70"

            # In-range moves work; out-of-range (absolute and relative) do not.
            async with s.post(
                base + "/printer/gcode/script", json={"script": "G1 X150"}
            ) as r:
                assert r.status == 200
            async with s.post(
                base + "/printer/gcode/script", json={"script": "G1 X700"}
            ) as r:
                assert r.status == 400
                assert "out of range" in (await r.text()).lower()
            async with s.post(
                base + "/printer/gcode/script", json={"script": "G91\nG1 X100"}
            ) as r:
                assert r.status == 400
            async with s.post(
                base + "/printer/gcode/script", json={"script": "G90\nG1 Y-1"}
            ) as r:
                assert r.status == 400
            assert bridge.s.position["x"] == 150.0
            assert bridge.s.position["y"] == 0.0

            # Heater targets above max_temp are rejected before reaching the printer.
            for script in ("M104 S700", "M140 S700", "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=241"):
                async with s.post(
                    base + "/printer/gcode/script", json={"script": script}
                ) as r:
                    assert r.status == 400, script
                    assert "max_temp" in (await r.text()).lower()
            async with s.post(
                base + "/printer/gcode/script",
                json={"script": "SET_HEATER_TEMPERATURE HEATER=heater_bed TARGET=71"},
            ) as r:
                assert r.status == 400
            async with s.post(
                base + "/printer/gcode/script", json={"script": "M104 S240"}
            ) as r:
                assert r.status == 200
            async with s.post(
                base + "/printer/gcode/script", json={"script": "M140 S70"}
            ) as r:
                assert r.status == 200
            # The fake printer's periodic reports may arrive out of order right
            # after the command; wait for the new targets to settle.
            for _ in range(60):
                if bridge.s.nozzle_target == 240.0 and bridge.s.bed_target == 70.0:
                    break
                await asyncio.sleep(0.05)
            assert bridge.s.nozzle_target == 240.0
            assert bridge.s.bed_target == 70.0


class FakeSpoolmanServer:
    def __init__(self):
        self.port = free_port()
        self.usage: list[tuple[int, float]] = []
        self.created: dict | None = None
        self.runner = None

    async def start(self):
        from aiohttp import web as aweb

        app = aweb.Application()
        app.router.add_get("/api/v1/info", self._info)
        app.router.add_get("/api/v1/spool", self._list_spools)
        app.router.add_get("/api/v1/spool/{sid}", self._get_spool)
        app.router.add_post("/api/v1/spool", self._create_spool)
        app.router.add_put("/api/v1/spool/{sid}/use", self._use_spool)
        self.runner = aweb.AppRunner(app, access_log=None)
        await self.runner.setup()
        site = aweb.TCPSite(self.runner, "127.0.0.1", self.port)
        await site.start()

    async def stop(self):
        if self.runner:
            await self.runner.cleanup()

    async def _info(self, request):
        from aiohttp import web as aweb

        return aweb.json_response({"version": "0.22.0-test"})

    async def _list_spools(self, request):
        from aiohttp import web as aweb

        return aweb.json_response(
            [
                {"id": 1, "name": "PLA White", "filament": {"material": "PLA"}},
                {"id": 2, "name": "PETG Black", "filament": {"material": "PETG"}},
            ]
        )

    async def _get_spool(self, request):
        from aiohttp import web as aweb

        sid = int(request.match_info["sid"])
        if sid not in (1, 2):
            return aweb.json_response({"message": "Spool not found"}, status=404)
        return aweb.json_response({"id": sid, "name": f"Spool {sid}"})

    async def _create_spool(self, request):
        from aiohttp import web as aweb

        self.created = await request.json()
        return aweb.json_response({"id": 99, **self.created})

    async def _use_spool(self, request):
        from aiohttp import web as aweb

        sid = int(request.match_info["sid"])
        body = await request.json()
        self.usage.append((sid, float(body.get("use_length") or 0.0)))
        return aweb.json_response({"id": sid})


@pytest.mark.asyncio
async def test_spoolman_component_emulation(tmp_path, monkeypatch):
    fake_spoolman = FakeSpoolmanServer()
    await fake_spoolman.start()
    conf = (
        "[spoolman]\n"
        f"server: http://127.0.0.1:{fake_spoolman.port}\n"
        "sync_rate: 60\n"
    )
    try:
        async with stack(tmp_path, monkeypatch, moonraker_conf=conf) as (
            fake,
            bridge,
            server,
            store,
            base,
        ):
            # Freeze printer polling so it cannot overwrite simulated print state.
            for task in (bridge._task, bridge._pos_task):
                if task:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            assert server.spoolman is not None
            assert server.spoolman.sync_rate == 60.0
            async with aiohttp.ClientSession() as s:
                async with s.get(base + "/server/info") as r:
                    info = (await r.json())["result"]
                assert "spoolman" in info["components"]

                await server.spoolman._check_connection()
                async with s.get(base + "/server/spoolman/status") as r:
                    status = (await r.json())["result"]
                assert status["spoolman_connected"] is True
                assert status["spool_id"] is None
                assert status["pending_reports"] == []

                # Mainsail proxy call with use_v2_response (as its Spoolman panel does).
                async with s.post(
                    base + "/server/spoolman/proxy",
                    json={
                        "request_method": "GET",
                        "path": "/v1/spool",
                        "use_v2_response": True,
                    },
                ) as r:
                    assert r.status == 200
                    proxy = (await r.json())["result"]
                assert proxy["error"] is None
                assert [sp["id"] for sp in proxy["response"]] == [1, 2]

                # Proxy POST with body.
                async with s.post(
                    base + "/server/spoolman/proxy",
                    json={
                        "request_method": "POST",
                        "path": "/v1/spool",
                        "body": {"name": "New spool"},
                    },
                ) as r:
                    assert r.status == 200
                    created = (await r.json())["result"]
                assert created["id"] == 99
                assert fake_spoolman.created == {"name": "New spool"}

                # Active spool selection (Mainsail sends server.spoolman.post_spool_id).
                result = await server.dispatch_rpc(
                    "server.spoolman.post_spool_id", {"spool_id": 2}
                )
                assert result == {"spool_id": 2}
                async with s.get(base + "/server/spoolman/status") as r:
                    assert (await r.json())["result"]["spool_id"] == 2
                assert server.db.data["moonraker"]["spoolman.spool_id"] == 2

                # Filament usage from supplies_usage is reported to Spoolman.
                bridge.s.print_state = "printing"
                bridge.jobs.begin("usage.gcode")
                server.spoolman._track_usage()  # anchor at job start
                bridge.jobs.update_active(filament_used=120.0)
                server.spoolman._track_usage()
                bridge.jobs.update_active(filament_used=170.0)
                server.spoolman._track_usage()
                await server.spoolman.flush_pending()
                assert fake_spoolman.usage
                assert {sid for sid, _ in fake_spoolman.usage} == {2}
                assert sum(used for _, used in fake_spoolman.usage) == pytest.approx(170.0)

                # Empty post_spool_id clears the active spool.
                cleared = await server.dispatch_rpc("server.spoolman.post_spool_id", {})
                assert cleared == {"spool_id": None}
                # Invalid path is rejected like Moonraker does.
                async with s.post(
                    base + "/server/spoolman/proxy",
                    json={"request_method": "GET", "path": "/v2/spool"},
                ) as r:
                    assert r.status == 400
    finally:
        await fake_spoolman.stop()


@pytest.mark.asyncio
async def test_config_files_visible_and_editable(tmp_path, monkeypatch):
    async with stack(tmp_path, monkeypatch) as (fake, bridge, server, store, base):
        async with aiohttp.ClientSession() as s:
            # Config root lists printer.cfg and moonraker.conf for Mainsail/Fluidd.
            async with s.get(base + "/server/info") as r:
                info = (await r.json())["result"]
            assert "config" in info["registered_directories"]
            async with s.get(base + "/server/files/list?root=config") as r:
                entries = (await r.json())["result"]
            assert [e["path"] for e in entries] == ["printer.cfg", "moonraker.conf"]

            async with s.get(base + "/server/files/config/printer.cfg") as r:
                assert r.status == 200
                assert "max_temp" in await r.text()
            async with s.get(base + "/server/files/config/moonraker.conf") as r:
                assert r.status == 200
                assert "[telegram]" in await r.text()

            async with s.ws_connect(base + "/websocket") as ws:
                msg, _ = await rpc(ws, 1, "server.files.get_directory", {"path": "config"})
                names = [f["filename"] for f in msg["result"]["files"]]
                assert names == ["printer.cfg", "moonraker.conf"]
                msg, _ = await rpc(ws, 2, "server.files.roots", {})
                assert any(root["name"] == "config" for root in msg["result"])

            # Saving from the Mainsail/Fluidd editor uses root=config + path="".
            new_conf = "[telegram]\n# empty\n[spoolman]\n[test_section]\nvalue: 1\n"
            form = aiohttp.FormData()
            form.add_field("file", new_conf, filename="moonraker.conf", content_type="text/plain")
            form.add_field("root", "config")
            form.add_field("path", "")
            async with s.post(base + "/server/files/upload", data=form) as r:
                assert r.status == 201, await r.text()
                body = await r.json()
                assert body["item"] == {"path": "moonraker.conf", "root": "config"}
            assert server._conf_path.read_text(encoding="utf-8") == new_conf
            assert server._conf_path.stat().st_mode & 0o777 == 0o600

            # "Save & Restart" calls server.restart; reload moonraker.conf in place.
            async with s.ws_connect(base + "/websocket") as ws:
                msg, _ = await rpc(ws, 3, "server.restart", {})
                assert msg["result"] == "ok"
            assert server._conf["test_section"]["value"] == "1"

            # printer.cfg can also be saved with its normal 0644 permissions.
            printer_text = bridge._printer_cfg_path.read_text(encoding="utf-8")
            form = aiohttp.FormData()
            form.add_field("file", printer_text, filename="printer.cfg", content_type="text/plain")
            form.add_field("root", "config")
            form.add_field("path", "")
            async with s.post(base + "/server/files/upload", data=form) as r:
                assert r.status == 201, await r.text()
            assert bridge._printer_cfg_path.read_text(encoding="utf-8") == printer_text
            assert bridge._printer_cfg_path.stat().st_mode & 0o777 == 0o644

            # Arbitrary config files and subdirectories are rejected.
            form = aiohttp.FormData()
            form.add_field("file", "x", filename="evil.cfg", content_type="text/plain")
            form.add_field("root", "config")
            form.add_field("path", "")
            async with s.post(base + "/server/files/upload", data=form) as r:
                assert r.status == 400
            form = aiohttp.FormData()
            form.add_field("file", "x", filename="moonraker.conf", content_type="text/plain")
            form.add_field("root", "config")
            form.add_field("path", "../printers")
            async with s.post(base + "/server/files/upload", data=form) as r:
                assert r.status == 400


@pytest.mark.asyncio
async def test_upstream_telegram_conf_visible_and_editable(tmp_path, monkeypatch):
    async with stack(tmp_path, monkeypatch) as (fake, bridge, server, store, base):
        cfg_dir = bridge._printer_cfg_path.parent
        bot_dir = tmp_path / "bot-config"
        bot_dir.mkdir()
        real_conf = bot_dir / "telegram.conf"
        real_conf.write_text("[bot]\nbot_token: old\n", encoding="utf-8")
        os.chmod(real_conf, 0o600)
        link = cfg_dir / "telegram.conf"
        link.symlink_to(real_conf)

        async with aiohttp.ClientSession() as s:
            async with s.get(base + "/server/files/list?root=config") as r:
                entries = (await r.json())["result"]
            assert [e["path"] for e in entries] == [
                "printer.cfg",
                "moonraker.conf",
                "telegram.conf",
            ]
            async with s.get(base + "/server/files/config/telegram.conf") as r:
                assert r.status == 200
                assert "bot_token: old" in await r.text()

            new_conf = "[bot]\nbot_token: new\n"
            form = aiohttp.FormData()
            form.add_field("file", new_conf, filename="telegram.conf", content_type="text/plain")
            form.add_field("root", "config")
            form.add_field("path", "")
            async with s.post(base + "/server/files/upload", data=form) as r:
                assert r.status == 201, await r.text()

            # Saving edits updates the symlink target, keeps the link intact and mode 0600.
            assert link.is_symlink()
            assert real_conf.read_text(encoding="utf-8") == new_conf
            assert real_conf.stat().st_mode & 0o777 == 0o600


@pytest.mark.asyncio
async def test_restart_and_host_power_buttons(tmp_path, monkeypatch):
    import kobra_x_mainsail_and_fluidd.moonraker as moonraker_mod

    power_calls: list[str] = []
    # Never run a real host reboot/shutdown from tests.
    monkeypatch.setattr(moonraker_mod, "_host_power_command", lambda action: ["true"])
    monkeypatch.setattr(moonraker_mod, "_run_host_power", lambda action: power_calls.append(action))
    monkeypatch.setattr(moonraker_mod, "HOST_POWER_DELAY", 0.05)

    async def request_and_restart(ws, req_id, method, params):
        await ws.send_json(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        )
        result = None
        seen_disconnected = False
        events: list[str] = []
        while True:
            msg = await asyncio.wait_for(ws.receive_json(), 5)
            if msg.get("id") == req_id:
                result = msg.get("result")
                assert result == "ok"
            kind = msg.get("method")
            if kind == "notify_klippy_disconnected":
                seen_disconnected = True
                events = ["disconnected"]
            elif kind == "notify_klippy_ready" and seen_disconnected:
                events.append("ready")
            if result is not None and events and events[-1] == "ready":
                return result, events

    async def wait_for_power_calls(expected: int) -> None:
        for _ in range(60):
            if len(power_calls) >= expected:
                return
            await asyncio.sleep(0.05)

    async with stack(tmp_path, monkeypatch) as (fake, bridge, server, store, base):
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(base + "/websocket") as ws:
                # RPC used by Fluidd and the Telegram bot.
                _, events = await request_and_restart(ws, 1, "printer.restart", {})
                assert events == ["disconnected", "ready"]

                # G-code sent by Mainsail top menu ("Restart Klipper").
                _, events = await request_and_restart(
                    ws, 2, "printer.gcode.script", {"script": "RESTART"}
                )
                assert events == ["disconnected", "ready"]

                # Host reboot/shutdown buttons run the host command after replying.
                await ws.send_json(
                    {"jsonrpc": "2.0", "id": 3, "method": "machine.reboot", "params": {}}
                )
                while True:
                    msg = await asyncio.wait_for(ws.receive_json(), 5)
                    if msg.get("id") == 3:
                        assert msg["result"] == "ok"
                        break
                await wait_for_power_calls(1)
                assert power_calls == ["reboot"]

                await ws.send_json(
                    {"jsonrpc": "2.0", "id": 4, "method": "machine.shutdown", "params": {}}
                )
                while True:
                    msg = await asyncio.wait_for(ws.receive_json(), 5)
                    if msg.get("id") == 4:
                        assert msg["result"] == "ok"
                        break
                await wait_for_power_calls(2)
                assert power_calls == ["reboot", "poweroff"]


@pytest.mark.asyncio
async def test_spoolman_not_configured(tmp_path, monkeypatch):
    async with stack(tmp_path, monkeypatch) as (fake, bridge, server, store, base):
        assert server.spoolman is None
        assert server._conf_path.is_file()
        text = server._conf_path.read_text(encoding="utf-8")
        assert "[spoolman]" in text and "[telegram]" in text
        async with aiohttp.ClientSession() as s:
            async with s.get(base + "/server/info") as r:
                info = (await r.json())["result"]
            assert "spoolman" not in info["components"]
            async with s.get(base + "/server/spoolman/status") as r:
                assert r.status == 404


@pytest.mark.asyncio
async def test_telegram_bot_commands_and_notifications(tmp_path, monkeypatch):
    from kobra_x_mainsail_and_fluidd import telegram_bot as tg_module
    from kobra_x_mainsail_and_fluidd.telegram_bot import TelegramBot

    async with stack(tmp_path, monkeypatch) as (fake, bridge, server, store, base):
        # Freeze printer polling so simulated state transitions stay deterministic.
        for task in (bridge._task, bridge._pos_task):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        bot = TelegramBot(
            server,
            {
                "token": "test-token",
                "chat_id": "111, 222",
                "notify_start": "true",
                "proxy": "http://user:p%40ss@127.0.0.1:1081",
            },
        )
        assert bot.chat_ids == [111, 222]
        assert bot.token == "test-token"
        assert bot.proxy == "http://127.0.0.1:1081"
        assert bot.proxy_auth is not None and bot.proxy_auth.login == "user"
        assert bot.proxy_auth.password == "p@ss"
        assert bot._proxy_kwargs() == {"proxy": "http://127.0.0.1:1081", "proxy_auth": bot.proxy_auth}

        sent: list[tuple[int, str]] = []

        async def fake_send(chat_id, text):
            sent.append((chat_id, text))

        calls: list[tuple[str, dict]] = []

        async def fake_api(method, payload=None, files=None):
            calls.append((method, payload or {}))
            return {"ok": True}

        bot.send_message = fake_send
        bot._api = fake_api

        # Commands are only served for whitelisted chats.
        await bot._handle_update({"message": {"chat": {"id": 999}, "text": "/status"}})
        assert sent == []
        await bot._handle_update({"message": {"chat": {"id": 111}, "text": "/status@MyBot"}})
        assert sent and sent[0][0] == 111
        assert "ожидание" in sent[0][1]
        assert "Сопло:" in sent[0][1]

        paused = {"n": 0}
        resumed = {"n": 0}
        cancelled = {"n": 0}

        async def fake_pause():
            paused["n"] += 1

        async def fake_resume():
            resumed["n"] += 1

        async def fake_cancel():
            cancelled["n"] += 1

        bridge.pause = fake_pause
        bridge.resume = fake_resume
        bridge.cancel = fake_cancel

        bridge.s.print_state = "printing"
        sent.clear()
        await bot._handle_command(111, "pause")
        assert paused["n"] == 1
        assert "пауза" in sent[-1][1].lower() or "паузы" in sent[-1][1].lower()

        bridge.s.print_state = "paused"
        await bot._handle_command(111, "resume")
        assert resumed["n"] == 1

        # /cancel asks for confirmation via inline keyboard; callback performs it.
        sent.clear()
        await bot._handle_command(111, "cancel")
        assert not sent  # sent through _api sendMessage with markup
        assert calls[-1][0] == "sendMessage"
        assert calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "cancel:yes"

        bridge.s.print_state = "paused"
        await bot._handle_callback(
            111,
            {
                "id": "cb1",
                "data": "cancel:yes",
                "message": {"message_id": 7, "chat": {"id": 111}},
            },
        )
        assert cancelled["n"] == 1

        # /photo sends a JPEG when the camera snapshot succeeds.
        bridge.s.camera_url = "rtsp://127.0.0.1/cam"

        async def fake_snapshot(url, timeout=10.0):
            return b"\xff\xd8\xff\xd9"

        async def fake_ensure_camera():
            return True

        bridge.ensure_camera = fake_ensure_camera
        monkeypatch.setattr(tg_module.camera, "snapshot", fake_snapshot)
        calls.clear()
        await bot._handle_command(111, "photo")
        assert calls[-1][0] == "sendPhoto"

        # Notification state machine.
        sent.clear()
        bot._last_state = "standby"
        bot._last_kobra = "free"
        bot._last_connected = True
        bot._last_filename = ""
        bot._active_notified = False
        bridge.s.connected = True
        bridge.s.filename = "Benchy.gcode"
        bridge.s.print_state = "printing"
        bridge.s.kobra_state = "nozzle_heating"
        await bot._check_state()
        assert any("Печать начата: Benchy.gcode" in text for _, text in sent)
        assert len(sent) == 2  # both chats

        sent.clear()
        bridge.s.print_state = "paused"
        bridge.s.kobra_state = "paused"
        await bot._check_state()
        assert any("на паузе" in text for _, text in sent)

        sent.clear()
        bridge.s.print_state = "printing"
        bridge.s.kobra_state = "printing"
        await bot._check_state()
        assert any("продолжена" in text for _, text in sent)

        sent.clear()
        bridge.s.print_state = "complete"
        bridge.s.kobra_state = "finished"
        bridge.s.filename = ""
        await bot._check_state()
        assert any("Печать завершена: Benchy.gcode" in text for _, text in sent)

        sent.clear()
        await bot._check_state()
        assert sent == []


@pytest.mark.asyncio
async def test_printer_folder_always_listed_and_refreshes_ui(tmp_path, monkeypatch):
    async with stack(tmp_path, monkeypatch) as (fake, bridge, server, store, base):
        # Even with no printer connection/cache the virtual printer/ folder exists
        # in the gcodes root listing (prevents a UI loaded during startup caching
        # a root without it).
        bridge.s.connected = False
        bridge._remote_cache.clear()
        listing = await server._files_get_directory({"root": "gcodes"})
        assert "printer" in [d["dirname"] for d in listing["dirs"]]

        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(base.replace("http://", "ws://") + "/websocket") as ws:
                await asyncio.sleep(0.2)
                while True:
                    try:
                        await asyncio.wait_for(ws.receive_json(), 0.1)
                    except asyncio.TimeoutError:
                        break
                bridge._notify_files_changed()
                msg = await asyncio.wait_for(ws.receive_json(), 2)
                assert msg["method"] == "notify_filelist_changed"
                assert msg["params"][0]["action"] == "root_update"
                assert msg["params"][0]["item"]["root"] == "gcodes"


@pytest.mark.asyncio
async def test_ui_ports_serve_both_uis_and_pin_primary(tmp_path, monkeypatch):
    ui_base = tmp_path / "share" / "ui"
    (ui_base / "mainsail").mkdir(parents=True)
    (ui_base / "mainsail" / "index.html").write_text("<html>MAINSAIL-MARK</html>", encoding="utf-8")
    (ui_base / "fluidd").mkdir(parents=True)
    (ui_base / "fluidd" / "index.html").write_text("<html>FLUIDD-MARK</html>", encoding="utf-8")
    p1 = free_port()
    p2 = free_port()
    while p2 == p1:
        p2 = free_port()
    # Active UI is Fluidd, but Mainsail is pinned to the primary port.
    async with stack(
        tmp_path,
        monkeypatch,
        port=p1,
        ui_ports={"mainsail": p1, "fluidd": p2},
        active_ui="fluidd",
    ) as (fake, bridge, server, store, base):
        async with aiohttp.ClientSession() as s:
            async with s.get(base + "/") as r:
                assert r.status == 200
                assert "MAINSAIL-MARK" in await r.text()
            async with s.get(f"http://127.0.0.1:{p2}/") as r:
                assert r.status == 200
                assert "FLUIDD-MARK" in await r.text()
            # Both ports expose the full Moonraker API.
            async with s.get(f"http://127.0.0.1:{p2}/server/info") as r:
                assert r.status == 200
                assert "result" in await r.json()
            async with s.ws_connect(f"ws://127.0.0.1:{p2}/websocket") as ws:
                await asyncio.sleep(0.1)
                msg, _ = await rpc(ws, 1, "printer.info", {})
                assert msg.get("result", {}).get("state")
            # Unpinned extra site serves its fixed UI even if active UI changes.
            async with s.get(f"http://127.0.0.1:{p2}/assets/app.js") as r:
                assert r.status == 404


def test_port_configuration_operations(tmp_path, monkeypatch):
    monkeypatch.setenv("KOBRA_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("KOBRA_DATA_DIR", str(tmp_path / "share"))
    from kobra_x_mainsail_and_fluidd.config import Config, load_config, save_config
    from kobra_x_mainsail_and_fluidd.operations import (
        OperationError,
        set_printer_port,
        set_printer_ui_port,
        ui_endpoints_for,
    )

    a = PrinterConfig(id="a", name="A", ip="10.0.0.1", port=7125)
    b = PrinterConfig(id="b", name="B", ip="10.0.0.2", port=7126)
    save_config(Config(printers=[a, b]))

    with pytest.raises(OperationError):
        set_printer_port("a", 7126)
    with pytest.raises(OperationError):
        set_printer_port("a", 70000)

    p = set_printer_port("a", 8080)
    assert p.port == 8080
    p = set_printer_ui_port("a", "fluidd", 8081)
    assert p.ui_ports == {"fluidd": 8081}
    with pytest.raises(OperationError):
        set_printer_ui_port("b", "mainsail", 8081)
    with pytest.raises(OperationError):
        set_printer_ui_port("b", "mainsail", 8080)

    # A UI port equal to the printer's primary port pins that UI to it.
    p = set_printer_ui_port("a", "mainsail", 8080)
    assert p.ui_ports["mainsail"] == 8080
    with pytest.raises(OperationError):
        set_printer_ui_port("a", "fluidd", 8080)

    eps = ui_endpoints_for(p, "fluidd")
    assert [e["ui"] for e in eps] == ["mainsail", "fluidd"]
    assert [e["port"] for e in eps] == [8080, 8081]
    assert eps[0]["primary"] is True and eps[1]["primary"] is False

    p = set_printer_ui_port("a", "mainsail", None)
    assert "mainsail" not in p.ui_ports
    cfg = load_config()
    assert cfg.printers[0].port == 8080
    # 7125 is free; 7126 (printer B), 8080 and 8081 must be skipped.
    assert cfg.next_port() == 7125
    cfg.printers.append(PrinterConfig(id="c", name="C", ip="10.0.0.3", port=7125))
    assert cfg.next_port() == 7127
