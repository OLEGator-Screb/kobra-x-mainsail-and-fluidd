"""Async wrapper around Anycubic's LAN MQTT protocol.

Protocol summary (reverse engineered by the Kobralink project):
  * TLS MQTT on port 9883 with the Anycubic Slicer client certificate.
  * Subscribe: anycubic/anycubicCloud/v1/printer/public/<modeId>/<deviceId>/#
  * Publish:   anycubic/anycubicCloud/v1/slicer/printer/<modeId>/<deviceId>/<type>
  * Web cmd:   anycubic/anycubicCloud/v1/web/printer/<modeId>/<deviceId>/<type>
  * JSON payload: {"type", "action", "msgid", "timestamp", "data"}
  * Report: .../public/.../<type>/report with extra "state"/"code"/"msg".
"""

from __future__ import annotations

import asyncio
import json
import ssl
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import aiohttp
import paho.mqtt.client as mqtt

from . import __version__
from .config import certs_dir

UPLOAD_OK_CODES = {0, 200}

# Print-preparation phases reported on print/report (firmware 2.0.x reports
# each phase on its own). A start report in one of these phases (past
# "checking") proves the printer really began the job.
PRE_PRINT = {
    "preheating",
    "auto_leveling",
    "checking",
    "updated",
    "init",
    "hotbed_heating",
    "nozzle_heating",
    "nozzle_cooling",
    "nozzle_cooling_off",
    "hotbed_cooling_off",
    "nozzle_purging",
    "nozzle_wiping",
    "frequency_sweeping",
    "z_offset_calibrating",
    "extfilbox_filament_feeding",
    "ace_filament_feeding",
    "ace_filament_unfeeding",
}
# stoped codes meaning the user stopped the print, not a fault.
CANCEL_CODES = (None, 0, 200, 10601)
# Seconds start_print watches a fresh task for the printer ending it by itself.
START_WATCH = 5.0


def _start_outcome(payload: dict[str, Any] | None) -> bool | None:
    """True: the job is confirmed running (a start report past "checking").
    False: the printer ended the fresh task (stoped/failed on start/stop).
    None: not decided yet (checking/printing and anything else: a wrong
    filepath also reports both before ending)."""
    if not isinstance(payload, dict):
        return None
    state = payload.get("state")
    if state in ("stoped", "failed") and payload.get("action") in ("start", "stop"):
        return False
    if payload.get("action") == "start" and state in PRE_PRINT and state != "checking":
        return True
    return None


class KobraMqttError(RuntimeError):
    def __init__(self, message: str, code: Any = None):
        super().__init__(message)
        self.code = code


@dataclass
class _Pending:
    msgid: str
    future: asyncio.Future
    report_key: str
    action: str | None
    report_registered: bool = False
    acked: bool = False


class KobraMqttClient:
    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        mode_id: str,
        device_id: str,
        port: int = 9883,
        client_id: str | None = None,
        connect_timeout: float = 15.0,
        http_port: int = 18910,
        cert_file: Path | None = None,
        key_file: Path | None = None,
        on_report: Callable[[str, dict[str, Any]], None] | None = None,
    ):
        self.host = host
        self.port = port
        self.http_port = http_port
        self.username = username
        self.password = password
        self.mode_id = mode_id
        self.device_id = device_id
        self.client_id = client_id or f"kobra-x-mainsail-and-fluidd-{uuid.uuid4().hex[:8]}"
        self.connect_timeout = connect_timeout
        self.on_report = on_report
        cdir = certs_dir()
        self.cert_file = cert_file or (cdir / "anycubic_slicer.crt")
        self.key_file = key_file or (cdir / "anycubic_slicer.key")

        self._client: mqtt.Client | None = None
        self._loop = asyncio.get_running_loop()
        self._connected = False
        self._conn_error: str | None = None
        self._connect_event = asyncio.Event()
        self._pending_by_msgid: dict[str, _Pending] = {}
        self._pending_by_report: dict[str, list[_Pending]] = {}
        self._report_watchers: list[
            tuple[str, Callable[[dict[str, Any]], bool], asyncio.Future]
        ] = []
        self._upload_url: str = ""
        self._closed_by_user = False
        self.start_timeout: float = 15.0
        self.start_watch: float = START_WATCH

    # ------------------------------------------------------------------
    # Topics
    # ------------------------------------------------------------------
    def _topic(self, kind: str, msg_type: str) -> str:
        return f"anycubic/anycubicCloud/v1/{kind}/printer/{self.mode_id}/{self.device_id}/{msg_type}"

    @property
    def subscribe_topic(self) -> str:
        return f"anycubic/anycubicCloud/v1/printer/public/{self.mode_id}/{self.device_id}/#"

    @property
    def connected(self) -> bool:
        return self._connected and self._client is not None and self._client.is_connected()

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------
    async def connect(self) -> None:
        if self.connected:
            return
        await self.disconnect()
        self._closed_by_user = False
        self._conn_error = None
        self._connected = False
        self._connect_event = asyncio.Event()
        self._connect_event.clear()

        client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=self.client_id,
            protocol=mqtt.MQTTv311,
            clean_session=True,
        )
        client.username_pw_set(self.username, self.password)
        try:
            client.tls_set(
                certfile=str(self.cert_file),
                keyfile=str(self.key_file),
                cert_reqs=ssl.CERT_NONE,
            )
            client.tls_insecure_set(True)
        except Exception as e:  # noqa: BLE001
            raise KobraMqttError(f"TLS setup failed: {e}") from e
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.on_connect_fail = self._on_connect_fail
        client.reconnect_delay_set(min_delay=1, max_delay=10)
        self._client = client

        try:
            client.connect_async(self.host, self.port, keepalive=60)
            client.loop_start()
        except Exception as e:  # noqa: BLE001
            self._client = None
            raise KobraMqttError(str(e)) from e

        try:
            await asyncio.wait_for(self._connect_event.wait(), timeout=self.connect_timeout)
        except asyncio.TimeoutError:
            await self.disconnect()
            raise KobraMqttError(f"MQTT connection timeout to {self.host}:{self.port}") from None
        if not self._connected:
            err = self._conn_error or "MQTT handshake failed"
            await self.disconnect()
            raise KobraMqttError(err)

    def _on_connect(self, client, userdata, flags, reason_code, properties=None) -> None:
        code = int(getattr(reason_code, "value", reason_code) or 0)
        if code != 0:
            self._conn_error = _mqtt_reason(code)
            self._loop.call_soon_threadsafe(self._connect_event.set)
            return
        try:
            client.subscribe(self.subscribe_topic, qos=0)
        except Exception as e:  # noqa: BLE001
            self._conn_error = f"subscribe failed: {e}"
            self._loop.call_soon_threadsafe(self._connect_event.set)
            return
        self._connected = True
        self._loop.call_soon_threadsafe(self._connect_event.set)

    def _on_connect_fail(self, client, userdata) -> None:
        self._conn_error = f"cannot connect to {self.host}:{self.port}"
        self._loop.call_soon_threadsafe(self._connect_event.set)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None) -> None:
        was_connected = self._connected
        self._connected = False
        if not self._closed_by_user:
            code = int(getattr(reason_code, "value", reason_code) or 0)
            if was_connected and code != 0:
                self._conn_error = _mqtt_reason(code)
            self._loop.call_soon_threadsafe(self._fail_pending)
            if was_connected:
                self._loop.call_soon_threadsafe(self._connect_event.set)

    def _on_message(self, client, userdata, msg) -> None:
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return
        if not isinstance(payload, dict):
            return
        suffix = "/".join(msg.topic.split("/")[-2:])
        if msg.topic.endswith("/response"):
            # Every request is acknowledged on .../response with our msgid and
            # empty fields (code 0). That only means "received"; it is never a
            # report and must not settle a request or touch printer state.
            self._loop.call_soon_threadsafe(self._handle_ack, payload)
            return
        self._loop.call_soon_threadsafe(self._handle_report, suffix, payload)

    async def disconnect(self) -> None:
        self._closed_by_user = True
        self._connected = False
        self._fail_pending()
        client = self._client
        self._client = None
        if client is not None:
            try:
                client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            try:
                client.loop_stop()
            except Exception:  # noqa: BLE001
                pass

    def _fail_pending(self) -> None:
        for p in list(self._pending_by_msgid.values()):
            if not p.future.done():
                p.future.set_result(None)
        self._pending_by_msgid.clear()
        self._pending_by_report.clear()
        for _, _, fut in list(self._report_watchers):
            if not fut.done():
                fut.set_result(None)
        self._report_watchers.clear()

    # ------------------------------------------------------------------
    # Reports / requests
    # ------------------------------------------------------------------
    def _handle_ack(self, payload: dict[str, Any]) -> None:
        msgid = payload.get("msgid")
        if not msgid:
            return
        pending = self._pending_by_msgid.get(str(msgid))
        if pending is not None:
            pending.acked = True

    @staticmethod
    def _action_matches(expected: str | None, actual: Any) -> bool:
        action = str(actual or "")
        if expected is None:
            return True
        if action == expected:
            return True
        # info/query is answered with action "report"; some firmware also
        # answers print/query with "report".
        if expected == "query" and action == "report":
            return True
        return False

    def _handle_report(self, suffix: str, payload: dict[str, Any]) -> None:
        msgid = payload.get("msgid")
        if msgid:
            pending = self._pending_by_msgid.get(str(msgid))
            if pending is not None:
                self._settle(pending, payload)
        action = payload.get("action")
        for pending in list(self._pending_by_report.get(suffix, [])):
            if pending.future.done():
                continue
            if self._action_matches(pending.action, action) or (
                msgid and str(msgid) == pending.msgid
            ):
                self._settle(pending, payload)
        for suffix_w, predicate, future in list(self._report_watchers):
            if suffix_w != suffix or future.done():
                continue
            try:
                if predicate(payload):
                    future.set_result(payload)
            except Exception:  # noqa: BLE001
                pass
        if self.on_report is not None:
            try:
                self.on_report(suffix, payload)
            except Exception:  # noqa: BLE001
                pass

    def _settle(self, pending: _Pending, payload: dict[str, Any] | None) -> None:
        if not pending.future.done():
            pending.future.set_result(payload)
        self._pending_by_msgid.pop(pending.msgid, None)
        if pending.report_registered:
            lst = self._pending_by_report.get(pending.report_key)
            if lst is not None:
                try:
                    lst.remove(pending)
                except ValueError:
                    pass
                if not lst:
                    self._pending_by_report.pop(pending.report_key, None)

    @staticmethod
    def _build_payload(msg_type: str, action: str, data: Any, msgid: str) -> str:
        return json.dumps(
            {
                "type": msg_type,
                "action": action,
                "msgid": msgid,
                "timestamp": int(time.time() * 1000),
                "data": data,
            },
            separators=(",", ":"),
        )

    async def request(
        self,
        msg_type: str,
        action: str,
        data: Any = None,
        timeout: float = 5.0,
        match_action: bool = False,
    ) -> dict[str, Any] | None:
        client = self._client
        if client is None or not self.connected:
            return None
        msgid = str(uuid.uuid4())
        report_key = f"{msg_type}/report"
        body = self._build_payload(msg_type, action, data, msgid)
        future: asyncio.Future = self._loop.create_future()
        pending = _Pending(
            msgid=msgid,
            future=future,
            report_key=report_key,
            action=action,
        )
        self._pending_by_msgid[msgid] = pending
        self._pending_by_report.setdefault(report_key, []).append(pending)
        pending.report_registered = True
        try:
            client.publish(self._topic("slicer", msg_type), body, qos=0)
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            acked = pending.acked
            self._settle(pending, None)
            if acked:
                # The printer acknowledged the request but sent no report in
                # time. Callers such as pause/stop treat this as "received";
                # the real state arrives separately in print/report.
                return {
                    "ack": True,
                    "type": msg_type,
                    "action": action,
                    "msgid": msgid,
                    "code": 0,
                    "data": None,
                }
            return None
        except Exception:  # noqa: BLE001
            self._settle(pending, None)
            return None

    def send(self, msg_type: str, action: str, data: Any = None) -> None:
        client = self._client
        if client is None or not self.connected:
            return
        body = self._build_payload(msg_type, action, data, str(uuid.uuid4()))
        client.publish(self._topic("slicer", msg_type), body, qos=0)

    def publish_web(self, msg_type: str, action: str, data: Any = None) -> None:
        client = self._client
        if client is None or not self.connected:
            return
        body = self._build_payload(msg_type, action, data, str(uuid.uuid4()))
        client.publish(self._topic("web", msg_type), body, qos=0)

    # ------------------------------------------------------------------
    # Convenience commands
    # ------------------------------------------------------------------
    def query_info(self, timeout: float = 5.0):
        return self.request("info", "query", None, timeout)

    def query_status(self, timeout: float = 4.0):
        return self.request("status", "query", None, timeout)

    def query_print(self, timeout: float = 3.0):
        return self.request("print", "query", None, timeout)

    def query_multi_color_box(self, timeout: float = 4.0):
        return self.request("multiColorBox", "getInfo", None, timeout)

    def query_axis(self, timeout: float = 2.0):
        return self.request("axis", "query", None, timeout)

    def query_light(self) -> None:
        self.publish_web("light", "query")

    def query_peripherals(self) -> None:
        self.send("peripherie", "query")

    def query_skip_objects(self, timeout: float = 3.0):
        return self.request("skip", "query_obj", None, timeout)

    def list_local_files(self, path: str = "/") -> None:
        self.send("file", "listLocal", {"page_num": 1, "page_size": 1000, "path": path})

    def delete_local_files(self, filenames: list[str], path: str = "/") -> None:
        self.send(
            "file",
            "deleteBatch",
            {"root": "local", "files": [{"path": path, "filename": f} for f in filenames]},
        )

    def request_file_details(self, filename: str) -> None:
        self.send("file", "fileDetails", {"root": "local", "filename": filename})

    def pause_print(self, taskid: str = "-1", timeout: float = 1.5):
        return self.request("print", "pause", {"taskid": taskid}, timeout=timeout)

    def resume_print(self, taskid: str = "-1", timeout: float = 1.5):
        return self.request("print", "resume", {"taskid": taskid}, timeout=timeout)

    def stop_print(self, taskid: str = "-1", timeout: float = 1.5):
        return self.request("print", "stop", {"taskid": taskid}, timeout=timeout)

    def skip_objects(self, names: list[str], timeout: float = 2.0):
        return self.request("skip", "start", {"objects_skip_parts": list(names)}, timeout=timeout)

    async def start_print(
        self,
        payload: dict[str, Any],
        timeout: float | None = None,
        watch: float | None = None,
    ) -> dict[str, Any]:
        """Send print/start and require proof that the printer accepted it.

        An ACK-only exchange (no report) is an error, not success. After the
        first start report (e.g. "checking") watch print/report for a few
        seconds: firmware 2.0.2.8 reports checking/printing and then ends the
        task with stop/stoped code 10111 when it cannot find the file (for
        example a wrong filepath). A start report in a later preparation
        phase confirms the job is really running.
        """
        if timeout is None:
            timeout = self.start_timeout
        if watch is None:
            watch = self.start_watch
        loop = asyncio.get_running_loop()
        watcher_future: asyncio.Future = loop.create_future()
        watcher = (
            "print/report",
            lambda report: _start_outcome(report) is not None,
            watcher_future,
        )
        self._report_watchers.append(watcher)
        try:
            reply = await self.request("print", "start", payload, timeout)
            if reply is None:
                raise KobraMqttError("No response from printer to print/start")
            if reply.get("ack") is True:
                raise KobraMqttError(
                    "Printer acknowledged print/start but reported no result"
                )
            end: dict[str, Any] | None
            outcome = _start_outcome(reply)
            if outcome is None and reply.get("state") == "failed":
                outcome = False
            end = reply if outcome is not None else None
            if end is None:
                try:
                    reported = await asyncio.wait_for(
                        asyncio.shield(watcher_future), timeout=watch
                    )
                except asyncio.TimeoutError:
                    reported = None
                if isinstance(reported, dict):
                    end = reported
            if end is not None and end.get("state") in ("stoped", "failed"):
                code = end.get("code")
                msg = str(end.get("msg") or "")
                if end.get("state") == "stoped" and code in CANCEL_CODES:
                    raise KobraMqttError(
                        "Printer stopped the print right after starting it", code=code
                    )
                raise KobraMqttError(
                    f"Printer ended print/start (code {code}): {msg}".strip(), code=code
                )
            return end if isinstance(end, dict) else reply
        finally:
            try:
                self._report_watchers.remove(watcher)
            except ValueError:
                pass

    def start_camera(self):
        return self.request("video", "startCapture", None, 8.0)

    def stop_camera(self):
        return self.request("video", "stopCapture")

    def set_fan(self, pct: float) -> None:
        self.send("fan", "setSpeed", {"fan_speed_pct": max(0, min(100, round(pct)))})

    def set_light(self, on: bool, brightness: int = 80) -> None:
        self.send("light", "control", {"type": 3, "status": 1 if on else 0, "brightness": brightness})

    def feed_filament(self, box_id: int, local_slot: int, feed_type: int) -> None:
        """Load (1), unload (2) or acknowledge/form-tip (3) a slot."""
        self.send(
            "multiColorBox",
            "feedFilament",
            {
                "multi_color_box": [
                    {
                        "id": int(box_id),
                        "feed_status": {
                            "slot_index": int(local_slot),
                            "type": int(feed_type),
                        },
                    }
                ]
            },
        )

    def set_slot_info(self, box_id: int, local_slot: int, material: str, color: list[int]) -> None:
        self.publish_web(
            "multiColorBox",
            "setInfo",
            {
                "multi_color_box": [
                    {
                        "id": int(box_id),
                        "slots": [{"index": int(local_slot), "type": material, "color": color}],
                    }
                ]
            },
        )

    def set_print_speed_mode(self, taskid: str, mode: int) -> None:
        self.publish_web("print", "update", {"taskid": taskid, "settings": {"print_speed_mode": mode}})

    def set_idle_temperature(self, nozzle: int | None = None, bed: int | None = None) -> None:
        if nozzle is not None and bed is not None:
            self.publish_web(
                "tempature",
                "set",
                {"type": 2, "target_nozzle_temp": round(nozzle), "target_hotbed_temp": round(bed)},
            )
        elif nozzle is not None:
            self.publish_web(
                "tempature",
                "set",
                {"type": 0, "target_nozzle_temp": round(nozzle), "target_hotbed_temp": 0},
            )
        elif bed is not None:
            self.publish_web(
                "tempature",
                "set",
                {"type": 1, "target_nozzle_temp": 0, "target_hotbed_temp": round(bed)},
            )

    def set_printing_temperature(self, taskid: str, nozzle: int | None = None, bed: int | None = None) -> None:
        if nozzle is not None:
            self.publish_web(
                "print",
                "update",
                {"taskid": taskid, "settings": {"target_nozzle_temp": round(nozzle)}},
            )
        if bed is not None:
            self.publish_web(
                "print",
                "update",
                {"taskid": taskid, "settings": {"target_hotbed_temp": round(bed)}},
            )

    def move_axis(self, axis: int, move_type: int, distance: float = 0):
        timeout = 30.0 if move_type == 2 else 5.0
        return self.request(
            "axis",
            "move",
            {"axis": axis, "move_type": move_type, "distance": distance},
            timeout,
            match_action=True,
        )

    def disable_steppers(self) -> None:
        self.send("axis", "turnOff")

    # ------------------------------------------------------------------
    # G-code upload (HTTP port 18910, multipart)
    # ------------------------------------------------------------------
    async def upload_gcode(self, filename: str, data: bytes, timeout: float = 180.0) -> dict[str, Any]:
        if not self._upload_url:
            info = await self.query_info()
            url = (((info or {}).get("data") or {}).get("urls") or {}).get("fileUploadurl")
            if url:
                self._upload_url = str(url)
        if not self._upload_url:
            raise KobraMqttError("Printer did not announce an upload URL (fileUploadurl)")
        idx = self._upload_url.find("?s=")
        if idx == -1:
            raise KobraMqttError(f"Upload URL has no session token: {self._upload_url}")
        token = self._upload_url[idx + 3 :]

        boundary = "------------------------a3a050b927d92a4c"
        sep = f"--{boundary}\r\n".encode()
        end = f"--{boundary}--\r\n".encode()
        part_filename = (
            sep
            + b'Content-Disposition: form-data; name="filename"\r\n\r\n'
            + filename.encode("utf-8")
            + b"\r\n"
        )
        part_head = (
            sep
            + (
                f'Content-Disposition: form-data; name="gcode"; filename="{filename}"\r\n'
                "Content-Type: application/octet-stream\r\n\r\n"
            ).encode()
        )
        part_tail = b"\r\n" + end
        body = part_filename + part_head + data + part_tail

        headers = {
            "Host": f"{self.host}:{self.http_port}",
            "User-Agent": "AnycubicSlicerNext/1.3.9.4",
            "Accept": "*/*",
            "X-BBL-Client-Name": "AnycubicSlicerNext",
            "X-BBL-Client-Type": "slicer",
            "X-BBL-Client-Version": "01.03.09.04",
            "X-BBL-Device-ID": str(uuid.uuid4()),
            "X-BBL-Language": "en-US",
            "X-BBL-OS-Type": "linux",
            "X-BBL-OS-Version": "6.0",
            "X-File-Length": str(len(data)),
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
            "Connection": "close",
        }
        url = f"http://{self.host}:{self.http_port}/gcode_upload?s={token}"
        client_timeout = aiohttp.ClientTimeout(total=timeout, connect=30, sock_read=timeout)
        try:
            async with aiohttp.ClientSession(timeout=client_timeout) as session:
                async with session.post(url, data=body, headers=headers) as resp:
                    text = await resp.text()
                    status = resp.status
        except Exception as e:  # noqa: BLE001
            raise KobraMqttError(f"Upload failed: {e}") from e
        try:
            parsed = json.loads(text)
        except Exception as e:  # noqa: BLE001
            raise KobraMqttError(
                f"Upload: unexpected response (HTTP {status}): {text[:200]!r}"
            ) from e
        if not isinstance(parsed, dict):
            raise KobraMqttError(f"Upload: unexpected response: {text[:200]!r}")
        code = parsed.get("code")
        if code is not None and int(code) not in UPLOAD_OK_CODES:
            msg = parsed.get("message", "")
            raise KobraMqttError(f"Upload refused by printer: code {code} {msg}".strip())
        return parsed


def _mqtt_reason(code: int) -> str:
    return {
        1: "Connection refused: incorrect protocol version",
        2: "Connection refused: invalid client identifier",
        3: "Connection refused: server unavailable",
        4: "Connection refused: bad username or password",
        5: "Connection refused: not authorised",
    }.get(code, f"MQTT connection refused (code {code})")
