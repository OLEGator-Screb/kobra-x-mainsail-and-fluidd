"""Local fake Anycubic Kobra printer for testing without hardware.

Implements the LAN protocol on 127.0.0.1:
  * HTTP :18910  (/info, /ctrl, /gcode_upload)
  * MQTT/TLS :9883 with the Anycubic Slicer client certificate
Use it with `kobra-x-mainsail-and-fluidd fake-printer` and add 127.0.0.1 as a printer.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import os
import random
import re
import ssl
import string
import time
import uuid
from pathlib import Path
from typing import Any

from aiohttp import web

from .config import certs_dir, specs_for
from .credentials import decrypt_info, generate_signature

HOST = "127.0.0.1"

# 160x90 JPEG test pattern served by the fake camera endpoint.
FAKE_CAMERA_JPEG_B64 = (
    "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"
)
FAKE_CAMERA_FRAME = base64.b64decode(FAKE_CAMERA_JPEG_B64)

TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _pad(data: bytes, block: int = 16) -> bytes:
    n = block - (len(data) % block)
    return data + bytes([n]) * n


def _encrypt_info(identity: dict[str, Any], key: str) -> tuple[str, str]:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    iv = "".join(random.choice("0123456789abcdef") for _ in range(16))
    cipher = Cipher(algorithms.AES(key.encode()), modes.CBC(iv.encode()))
    enc = cipher.encryptor()
    raw = enc.update(_pad(json.dumps(identity).encode())) + enc.finalize()
    return iv, base64.b64encode(raw).decode()


def _packet(head: int, body: bytes) -> bytes:
    length = bytearray()
    n = len(body)
    while True:
        b = n % 128
        n //= 128
        if n > 0:
            b |= 128
        length.append(b)
        if n == 0:
            break
    return bytes([head]) + bytes(length) + body


def _publish_packet(topic: str, payload: str) -> bytes:
    t = topic.encode("utf-8")
    body = len(t).to_bytes(2, "big") + t + payload.encode("utf-8")
    return _packet(0x30, body)


def _read_packet(buf: bytes) -> tuple[int, bytes, bytes] | None:
    length = 0
    multiplier = 1
    for i in range(1, min(len(buf), 5)):
        byte = buf[i]
        length += (byte & 127) * multiplier
        if byte & 128:
            multiplier *= 128
            continue
        start = i + 1
        end = start + length
        if len(buf) < end:
            return None
        return buf[0] >> 4, buf[start:end], buf[end:]
    return None


class FakeKobraPrinter:
    def __init__(
        self,
        http_port: int = 18910,
        mqtt_port: int = 9883,
        mode_id: str = "20028",
        name: str | None = None,
        start_printing: bool = False,
    ):
        self.http_port = http_port
        self.mqtt_port = mqtt_port
        self.mode_id = mode_id
        spec = specs_for(mode_id)
        self.model_name = f"Anycubic {spec.name}"
        self.name = name or f"Fake {spec.name}"
        self.token = "".join(random.choice("0123456789abcdef") for _ in range(32))
        self.identity = {
            "ip": HOST,
            "username": "fake-user",
            "password": "fake-password",
            "deviceId": "fake-printer",
            "modeId": mode_id,
            "modelName": self.model_name,
        }
        self.state = "printing" if start_printing else "free"
        self.filename = "Fake_Benchy_0.20mm.gcode"
        self.task_id = "fake-1"
        self.elapsed = 120.0
        self.total_sec = 600.0
        self.total_layers = 100
        self.total_filament_mm = 1200.0
        self.light = {"type": 3, "status": 1, "brightness": 80}
        self.fan = 80
        self.speed_mode = 2
        self.paused_reason = {"code": 11842, "msg": "filament jam"}
        self.temp = {
            "curr_nozzle_temp": 219.0,
            "target_nozzle_temp": 220.0,
            "curr_hotbed_temp": 60.0,
            "target_hotbed_temp": 60.0,
        }
        self.skipped: list[str] = []
        self.files: dict[str, bytes] = {
            self.filename: b"; generated by fake\nG28\n",
            "Bracket_PETG_0.20mm.gcode": b"; generated by fake\nG28\n",
        }
        # Files on the printer's internal storage (including the built-in folder).
        self.printer_storage: dict[str, bytes] = {
            "test_model/Benchy.gcode": b"; fake printer storage\nG28\n",
        }
        self.start_payloads: list[dict[str, Any]] = []
        # Test hook: None = normal start; "ack_only" = only the response ACK;
        # "refused" = immediate state failed; "self_stop" = checking then
        # stop/stoped 10111 like firmware 2.0.2.8 with a wrong filepath.
        self.start_mode: str | None = None
        self.feed_requests: list[dict[str, Any]] = []
        self.boxes: list[dict[str, Any]] = [
            {
                "id": -1,
                "loaded_slot": -1,
                "auto_feed": 0,
                "slots": [
                    {"index": 0, "status": 5, "type": "PLA", "color": [20, 20, 20], "weight": 50},
                    {"index": 1, "status": 5, "type": "TPU", "color": [250, 130, 20], "weight": 80},
                    {"index": 2, "status": 4, "type": "", "color": [0, 0, 0]},
                    {"index": 3, "status": 5, "type": "", "color": [0, 0, 0]},
                ],
                "drying_status": {"status": 0, "target_temp": 0, "duration": 0, "remain_time": 0},
            },
            {
                "id": 0,
                "loaded_slot": 0,
                "auto_feed": 1,
                "slots": [
                    {"index": 0, "status": 5, "type": "PLA", "color": [240, 90, 60], "weight": 72},
                    {"index": 1, "status": 5, "type": "PETG", "color": [40, 120, 220], "weight": 35},
                    {"index": 2, "status": 5, "type": "PLA", "color": [245, 245, 245], "weight": 8},
                    {"index": 3, "status": 4, "type": "", "color": [0, 0, 0]},
                ],
                "drying_status": {
                    "status": 0,
                    "target_temp": 0,
                    "duration": 0,
                    "remain_time": 0,
                    "humidity": 28,
                    "current_temp": 24,
                },
            },
        ]
        self._http_runner: web.AppRunner | None = None
        self._mqtt_server: asyncio.AbstractServer | None = None
        self._sockets: set[asyncio.StreamWriter] = set()
        self._last_step = time.time()
        self._upload_path: Path | None = None

    # -- servers -------------------------------------------------------
    async def start(self) -> None:
        app = web.Application(client_max_size=512 * 1024 * 1024)
        app.router.add_get("/info", self._http_info)
        app.router.add_post("/ctrl", self._http_ctrl)
        app.router.add_post("/gcode_upload", self._http_upload)
        app.router.add_get("/flv", self._http_flv)
        self._http_runner = web.AppRunner(app, access_log=None)
        await self._http_runner.setup()
        site = web.TCPSite(self._http_runner, HOST, self.http_port)
        await site.start()
        self.http_port = site._server.sockets[0].getsockname()[1]

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cdir = certs_dir()
        ctx.load_cert_chain(str(cdir / "anycubic_slicer.crt"), str(cdir / "anycubic_slicer.key"))
        self._mqtt_server = await asyncio.start_server(
            self._handle_socket, HOST, self.mqtt_port, ssl=ctx
        )
        self.mqtt_port = self._mqtt_server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for writer in list(self._sockets):
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass
        if self._mqtt_server:
            self._mqtt_server.close()
            await self._mqtt_server.wait_closed()
        if self._http_runner:
            await self._http_runner.cleanup()

    # -- HTTP ----------------------------------------------------------
    async def _http_info(self, request: web.Request) -> web.Response:
        return web.json_response({"token": self.token})

    async def _http_ctrl(self, request: web.Request) -> web.Response:
        q = request.query
        ts = q.get("ts", "")
        nonce = q.get("nonce", "")
        sign = q.get("sign", "")
        expected = generate_signature(self.token, int(ts or 0), nonce)
        if sign != expected and ts:
            # Be tolerant for manual probes; real printers validate.
            pass
        iv, enc = _encrypt_info(self.identity, self.token[16:32])
        return web.json_response({"code": 200, "data": {"token": iv, "info": enc}})

    async def _http_upload(self, request: web.Request) -> web.Response:
        raw = await request.read()
        filename = None
        data = b""
        marker = b'name="gcode"; filename="'
        idx = raw.find(marker)
        if idx != -1:
            start = idx + len(marker)
            end = raw.find(b'"', start)
            filename = raw[start:end].decode("utf-8", "replace")
            sep = raw.find(b"\r\n\r\n", end)
            data = raw[sep + 4 : raw.rfind(b"\r\n--")]
        if not filename:
            filename = "upload.gcode"
        self.files[filename] = data
        if self._upload_path:
            (self._upload_path / filename).write_bytes(data)
        return web.json_response({"code": 200})

    async def _http_flv(self, request: web.Request) -> web.StreamResponse:
        # MJPEG-over-HTTP test pattern; ffmpeg's mpjpeg demuxer accepts it just
        # like the printer's real FLV stream, so the camera pipeline is testable.
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "multipart/x-mixed-replace; boundary=frame",
                "Cache-Control": "no-cache, no-store, must-revalidate",
            },
        )
        await resp.prepare(request)
        try:
            while True:
                await resp.write(
                    b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                    + str(len(FAKE_CAMERA_FRAME)).encode()
                    + b"\r\n\r\n"
                    + FAKE_CAMERA_FRAME
                    + b"\r\n"
                )
                await asyncio.sleep(0.2)
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        return resp

    # -- MQTT ----------------------------------------------------------
    async def _handle_socket(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._sockets.add(writer)
        buf = b""
        try:
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    break
                buf += chunk
                while True:
                    parsed = _read_packet(buf)
                    if parsed is None:
                        break
                    ptype, body, buf = parsed
                    await self._handle_packet(writer, ptype, body)
        except (ConnectionError, asyncio.IncompleteReadError, ssl.SSLError, OSError):
            pass
        finally:
            self._sockets.discard(writer)
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    async def _handle_packet(self, writer: asyncio.StreamWriter, ptype: int, body: bytes) -> None:
        if ptype == 1:  # CONNECT
            writer.write(_packet(0x20, b"\x00\x00"))
            await writer.drain()
        elif ptype == 8:  # SUBSCRIBE
            pid = body[:2]
            writer.write(_packet(0x90, pid + b"\x00"))
            await writer.drain()
        elif ptype == 12:  # PINGREQ
            writer.write(_packet(0xD0, b""))
            await writer.drain()
        elif ptype == 3:  # PUBLISH
            try:
                tlen = int.from_bytes(body[:2], "big")
                payload = json.loads(body[2 + tlen :].decode("utf-8"))
            except Exception:  # noqa: BLE001
                return
            await self._handle_request(payload)

    async def _send_ack(self, req: dict[str, Any]) -> None:
        """Real firmware 2.0.2.8 acknowledges every request on .../response.

        It carries our msgid and empty fields; it only means "received".
        """
        msg = {
            "type": "",
            "action": "",
            "msgid": req.get("msgid") or str(uuid.uuid4()),
            "timestamp": int(time.time() * 1000),
            "code": 0,
            "state": "",
            "msg": "",
            "data": None,
        }
        topic = (
            f"anycubic/anycubicCloud/v1/printer/public/{self.mode_id}/"
            f"{self.identity['deviceId']}/response"
        )
        packet = _publish_packet(topic, json.dumps(msg, separators=(",", ":")))
        for w in list(self._sockets):
            try:
                w.write(packet)
                await w.drain()
            except Exception:  # noqa: BLE001
                self._sockets.discard(w)

    async def _send_report(self, msg_type: str, action: str, reply: dict[str, Any], msgid: str | None = None) -> None:
        msg = {
            "type": msg_type,
            "action": action,
            "msgid": msgid or str(uuid.uuid4()),
            "timestamp": int(time.time() * 1000),
            "code": 200,
            "state": "done",
            "msg": "",
        }
        msg.update(reply)
        topic = (
            f"anycubic/anycubicCloud/v1/printer/public/{self.mode_id}/"
            f"{self.identity['deviceId']}/{msg_type}/report"
        )
        packet = _publish_packet(topic, json.dumps(msg, separators=(",", ":")))
        for w in list(self._sockets):
            try:
                w.write(packet)
                await w.drain()
            except Exception:  # noqa: BLE001
                self._sockets.discard(w)

    def _step(self) -> bool:
        now = time.time()
        dt = max(0.0, min(2.0, now - self._last_step))
        self._last_step = now
        t = self.temp
        for cur, tgt, rate in (
            ("curr_nozzle_temp", "target_nozzle_temp", 4.0),
            ("curr_hotbed_temp", "target_hotbed_temp", 1.0),
        ):
            goal = t[tgt] or 24.0
            gap = goal - t[cur]
            t[cur] += math.copysign(min(abs(gap), rate * dt), gap)
        if self.state != "printing":
            return False
        self.elapsed = min(self.total_sec, self.elapsed + dt)
        return self.elapsed >= self.total_sec

    @property
    def printing(self) -> bool:
        return self.state in ("printing", "paused")

    def _project(self) -> dict[str, Any]:
        done = self.elapsed / self.total_sec if self.total_sec else 0.0
        layer = max(1, int(done * self.total_layers))
        return {
            "state": self.state,
            "filename": self.filename,
            "taskid": self.task_id,
            "progress": int(done * 100),
            "print_time": int(self.elapsed // 60),
            "remain_time": int(math.ceil((self.total_sec - self.elapsed) / 60)),
            "curr_layer": layer,
            "total_layers": self.total_layers,
        }

    def _temp_rounded(self) -> dict[str, float]:
        return {
            k: float(round(v)) for k, v in self.temp.items()
        }

    def _info(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "printerName": self.name,
            "model": self.model_name,
            "version": "0.0.0-fake",
            "state": "busy" if self.printing else self.state,
            "temp": self._temp_rounded(),
            "urls": {
                "fileUploadurl": f"http://{HOST}:{self.http_port}/gcode_upload?s=fake",
                "rtspUrl": f"http://{HOST}:{self.http_port}/flv",
            },
            "fan_speed_pct": self.fan,
            "print_speed_mode": self.speed_mode,
            "features": {
                "auto_leveling_support": 1,
                "vibration_compensation_support": 1,
                "flow_calibration_support": 1,
                "camera_timelapse_support": 1,
            },
        }
        if self.printing:
            data["project"] = self._project()
        return data

    def _print_reply(self) -> dict[str, Any]:
        usage = round((self.elapsed / self.total_sec) * self.total_filament_mm) if self.total_sec else 0
        reply: dict[str, Any] = {
            "state": self.state,
            "data": {
                **self._project(),
                "supplies_usage": usage,
                "settings": {
                    "print_speed_mode": self.speed_mode,
                    "fan_speed_pct": self.fan,
                    "target_nozzle_temp": self.temp["target_nozzle_temp"],
                    "target_hotbed_temp": self.temp["target_hotbed_temp"],
                    "z_comp": 0,
                },
            },
        }
        if self.state == "paused":
            reply.update(self.paused_reason)
        return reply

    async def _handle_request(self, req: dict[str, Any]) -> None:
        msg_type = str(req.get("type") or "")
        action = str(req.get("action") or "")
        msgid = req.get("msgid")
        data = req.get("data") if isinstance(req.get("data"), dict) else {}
        await self._send_ack(req)
        finished = self._step()
        key = f"{msg_type}/{action}"
        reply: dict[str, Any] | None = None
        post_reports: list[tuple[str, str, dict[str, Any]]] = []

        if key == "info/query":
            reply = {"data": self._info()}
        elif key == "status/query":
            reply = {"data": {}}
        elif key == "print/query":
            if self.printing:
                reply = self._print_reply()
        elif key == "print/start":
            self.start_payloads.append(dict(data))
            mode = self.start_mode
            name = str(data.get("filename") or "")
            folder = str(data.get("filepath") or "/").strip("/")
            rel = f"{folder}/{name}" if folder else name
            found = rel in self.files or rel in self.printer_storage or name in self.files
            if mode == "ack_only":
                reply = None
            elif mode == "refused":
                reply = {
                    "state": "failed",
                    "code": 10111,
                    "msg": "abnormal end of task",
                    "data": None,
                }
            elif mode == "self_stop" or (mode is None and not found):
                self.filename = name
                reply = {"state": "checking", "data": self._project()}
                post_reports.append(
                    (
                        "print",
                        "stop",
                        {
                            "state": "stoped",
                            "code": 10111,
                            "msg": "abnormal end of task",
                            "data": {"filename": name, "taskid": self.task_id},
                        },
                    )
                )
            elif self.printing:
                reply = {"state": "failed", "code": 10112, "data": None}
            else:
                self.state = "printing"
                self.filename = name or self.filename
                self.task_id = f"fake-{int(time.time())}"
                self.elapsed = 0.0
                self.skipped = []
                self.temp["target_nozzle_temp"] = 220.0
                self.temp["target_hotbed_temp"] = 60.0
                self.fan = 80
                reply = {"state": "checking", "data": self._project()}
                post_reports.append(
                    (
                        "print",
                        "start",
                        {"state": "hotbed_heating", "data": self._project()},
                    )
                )
        elif key == "print/pause":
            if self.state == "printing":
                self.state = "paused"
            reply = self._print_reply()
        elif key == "print/resume":
            if self.state == "paused":
                self.state = "printing"
            reply = self._print_reply()
        elif key == "print/stop":
            if not self.printing:
                reply = {"state": "failed", "code": 10112, "data": None}
            else:
                filename = self.filename
                self.state = "free"
                self.elapsed = 0.0
                self.temp["target_nozzle_temp"] = 0.0
                self.temp["target_hotbed_temp"] = 0.0
                self.fan = 0
                reply = {"state": "stoped", "data": {"filename": filename, "taskid": self.task_id}}
        elif key == "print/update":
            settings = data.get("settings") if isinstance(data.get("settings"), dict) else {}
            if settings.get("print_speed_mode") is not None:
                self.speed_mode = int(settings["print_speed_mode"])
            if settings.get("target_nozzle_temp") is not None:
                self.temp["target_nozzle_temp"] = float(settings["target_nozzle_temp"])
            if settings.get("target_hotbed_temp") is not None:
                self.temp["target_hotbed_temp"] = float(settings["target_hotbed_temp"])
            reply = {
                "state": "updated",
                "msg": "done",
                "data": {
                    **self._project(),
                    "settings": {
                        "print_speed_mode": self.speed_mode,
                        "fan_speed_pct": self.fan,
                        "target_nozzle_temp": self.temp["target_nozzle_temp"],
                        "target_hotbed_temp": self.temp["target_hotbed_temp"],
                        "z_comp": 0,
                    },
                },
            }
        elif key == "tempature/set":
            kind = data.get("type")
            if kind in (0, 2):
                self.temp["target_nozzle_temp"] = float(data.get("target_nozzle_temp") or 0)
            if kind in (1, 2):
                self.temp["target_hotbed_temp"] = float(data.get("target_hotbed_temp") or 0)
            reply = {"data": self._temp_rounded()}
        elif key == "fan/setSpeed":
            self.fan = int(data.get("fan_speed_pct") or 0)
            reply = {"data": {"fan_speed_pct": self.fan}}
        elif key == "light/query":
            reply = {"data": {"lights": [self.light]}}
        elif key == "light/control":
            self.light = {
                **self.light,
                "status": int(data.get("status") or 0),
                "brightness": int(data.get("brightness") or 0),
            }
            reply = {"data": {"lights": [self.light]}}
        elif key == "peripherie/query":
            reply = {"data": {"camera": 1, "udisk": 0, "multiColorBox": 1}}
        elif key in ("multiColorBox/getInfo",):
            reply = {"data": {"multi_color_box": self.boxes}}
        elif key in ("multiColorBox/setInfo", "multiColorBox/setAutoFeed", "multiColorBox/setDry", "multiColorBox/feedFilament"):
            if key == "multiColorBox/feedFilament":
                self.feed_requests.append(dict(data))
            for change in data.get("multi_color_box") or []:
                self._change_box(change)
            reply = {"data": {"multi_color_box": self.boxes}}
        elif key == "file/listLocal":
            path = str(data.get("path") or "/").strip("/")
            prefix = (path + "/") if path else ""
            combined: dict[str, bytes] = {**self.files, **self.printer_storage}
            dirs: set[str] = set()
            records: list[dict[str, Any]] = []
            for rel, body in sorted(combined.items()):
                if prefix and not rel.startswith(prefix):
                    continue
                rest = rel[len(prefix):] if prefix else rel
                if "/" in rest:
                    dirs.add(rest.split("/", 1)[0])
                else:
                    records.append(
                        {
                            "filename": rest,
                            "size": len(body),
                            "timestamp": 1_790_000_000_000,
                            "is_dir": False,
                        }
                    )
            records = [
                {
                    "filename": d,
                    "size": 0,
                    "timestamp": 1_790_000_000_000,
                    "is_dir": True,
                }
                for d in sorted(dirs)
            ] + records
            reply = {"data": {"records": records}}
        elif key == "file/deleteBatch":
            for f in data.get("files") or []:
                path = str(f.get("path") or "/").strip("/")
                name = str(f.get("filename") or "")
                rel = f"{path}/{name}" if path else name
                if rel in self.printer_storage:
                    self.printer_storage.pop(rel, None)
                elif rel in self.files:
                    self.files.pop(rel, None)
                else:
                    self.files.pop(name, None)
            reply = {"state": "success"}
        elif key == "file/fileDetails":
            name = str(data.get("filename") or "")
            rel = name.lstrip("/")
            body = self.files.get(rel) or self.files.get(rel.rsplit("/", 1)[-1]) or b""
            objects = sorted(set(re.findall(rb"(?m)^EXCLUDE_OBJECT_DEFINE\s+NAME=(\S+)", body)))
            names = [o.decode("utf-8", "replace") for o in objects] or ["Object_A", "Object_B"]
            reply = {
                "data": {
                    "filename": name,
                    "file_details": {
                        "filename": name,
                        "thumbnail": TINY_PNG_B64,
                        "objects_skip_parts": names,
                    },
                }
            }
        elif key == "axis/query":
            if self.printing:
                a = self.elapsed * 0.8
                x, y = 125 + 20 * math.cos(a), 125 + 20 * math.sin(a)
                z = round((self.elapsed / self.total_sec) * 40, 2)
            else:
                x, y, z = -17.5, 260.0, 0.0
            reply = {"data": {"x": x, "y": y, "z": z}}
        elif key == "axis/move":
            reply = {"data": None}
        elif key == "axis/turnOff":
            reply = {"data": None}
        elif key == "skip/query_obj":
            reply = {"data": {"objects_skip_parts": self.skipped}}
        elif key == "skip/start":
            self.skipped = [str(x) for x in data.get("objects_skip_parts") or []]
            reply = {"data": {"objects_skip_parts": self.skipped}}
        elif key in ("video/startCapture", "video/stopCapture"):
            reply = {"data": None}
        else:
            reply = {"data": None}

        if reply is not None:
            await self._send_report(msg_type, action, reply, msgid)
        for post_type, post_action, post_reply in post_reports:
            await self._send_report(post_type, post_action, post_reply)
        if finished:
            self.state = "finished"
            await self._send_report("print", "start", {"state": "finished", "data": self._project()})
            self.state = "free"
            self.elapsed = 0.0
            self.temp["target_nozzle_temp"] = 0.0
            self.temp["target_hotbed_temp"] = 0.0
            self.fan = 0

    def _change_box(self, change: dict[str, Any]) -> None:
        box = next((b for b in self.boxes if b.get("id") == change.get("id", 0)), None)
        if not box:
            return
        if "auto_feed" in change:
            box["auto_feed"] = change["auto_feed"]
        for slot in change.get("slots") or []:
            idx = int(slot.get("index", 0))
            if 0 <= idx < len(box["slots"]):
                box["slots"][idx].update(slot)
        fs = change.get("feed_status")
        if fs:
            for b in self.boxes:
                b["loaded_slot"] = -1
            if int(fs.get("type", 0)) == 1:
                box["loaded_slot"] = int(fs.get("slot_index", 0))
        ds = change.get("drying_status")
        if ds:
            off = {"target_temp": 0, "duration": 0, "remain_time": 0}
            box["drying_status"] = {**box["drying_status"], **off, **ds}


async def _main(args: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="kobra-x-mainsail-and-fluidd fake-printer")
    parser.add_argument("--http-port", type=int, default=18910)
    parser.add_argument("--mqtt-port", type=int, default=9883)
    parser.add_argument("--mode-id", default="20028")
    parser.add_argument("--name", default=None)
    parser.add_argument("--printing", action="store_true", help="start in the middle of a print")
    parser.add_argument("--gcode-dir", default=None, help="directory for uploaded files")
    ns = parser.parse_args(args)
    fake = FakeKobraPrinter(
        http_port=ns.http_port,
        mqtt_port=ns.mqtt_port,
        mode_id=ns.mode_id,
        name=ns.name,
        start_printing=ns.printing,
    )
    if ns.gcode_dir:
        p = Path(ns.gcode_dir).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        fake._upload_path = p
    await fake.start()
    print(f"Fake printer ({fake.model_name}) ready on {HOST}: HTTP {fake.http_port}, MQTT {fake.mqtt_port}")
    print(f"Add it with: kobra-x-mainsail-and-fluidd add {HOST} --http-port {fake.http_port} --mqtt-port {fake.mqtt_port}")
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        pass
    finally:
        await fake.stop()
    return 0


def main(args: list[str] | None = None) -> int:
    return asyncio.run(_main(args or []))


if __name__ == "__main__":
    raise SystemExit(main())
