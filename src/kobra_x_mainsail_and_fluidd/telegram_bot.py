"""Built-in Telegram bot for kobra-x-mainsail-and-fluidd.

Configured per printer in ``moonraker.conf``::

    [telegram]
    token: 123456789:AA...
    chat_id: 123456789
    proxy: http://127.0.0.1:1081   # optional HTTP proxy

Uses Telegram Bot API long polling over the aiohttp dependency the bridge
already requires (no extra packages). Only whitelisted chat IDs are served.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any
from urllib.parse import unquote, urlsplit

import aiohttp

from . import camera

log = logging.getLogger("kobra_x_mainsail_and_fluidd.telegram")


def _parse_proxy(raw: Any) -> tuple[str | None, aiohttp.BasicAuth | None]:
    """Parse an optional HTTP proxy URL, extracting Basic credentials."""
    value = str(raw or "").strip()
    if not value:
        return None, None
    parts = urlsplit(value)
    if parts.username is None:
        return value, None
    auth = aiohttp.BasicAuth(unquote(parts.username), unquote(parts.password or ""))
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = host + (f":{parts.port}" if parts.port else "")
    clean = f"{parts.scheme}://{netloc}{parts.path or ''}"
    return clean, auth

HELP_TEXT = (
    "Команды:\n"
    "/status — состояние принтера и текущей печати\n"
    "/pause — поставить печать на паузу\n"
    "/resume — продолжить печать\n"
    "/cancel — отменить печать (с подтверждением)\n"
    "/photo — снимок с камеры принтера\n"
    "/help — эта справка"
)

TERMINAL_KOBRA_STATES = {"finished", "stoped", "canceled", "failed"}


def _fmt_duration(seconds: float) -> str:
    total = max(0, int(round(float(seconds or 0))))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours} ч {minutes} мин"
    if minutes:
        return f"{minutes} мин {secs} с"
    return f"{secs} с"


class TelegramBot:
    def __init__(self, server: Any, section: dict[str, str]):
        self.server = server
        self.bridge = server.bridge
        self.token = str(section.get("token") or "").strip()
        self.proxy, self.proxy_auth = _parse_proxy(
            section.get("proxy") or os.environ.get("KOBRA_TELEGRAM_PROXY") or ""
        )
        self.chat_ids: list[int] = []
        raw_chats = str(section.get("chat_id") or section.get("chat_ids") or "")
        for part in raw_chats.replace(";", ",").split(","):
            part = part.strip()
            if not part:
                continue
            try:
                self.chat_ids.append(int(part))
            except ValueError:
                log.warning(
                    "[%s] Telegram: invalid chat_id %r ignored",
                    self.bridge.config.id,
                    part,
                )

        def flag(key: str, default: bool = True) -> bool:
            raw = str(section.get(key) or "").strip().lower()
            if not raw:
                return default
            return raw not in ("0", "false", "no", "off")

        self.notify_start = flag("notify_start")
        self.notify_finish = flag("notify_finish")
        self.notify_error = flag("notify_error")
        self.notify_pause = flag("notify_pause")
        self.session: aiohttp.ClientSession | None = None
        self._running = False
        self._poll_task: asyncio.Task | None = None
        self._notify_task: asyncio.Task | None = None
        self._offset = 0
        self._poll_error_logged = False
        # Notification state tracking
        self._last_state: str | None = None
        self._last_kobra: str | None = None
        self._last_connected: bool | None = None
        self._last_filename = ""
        self._active_notified = False

    # -- lifecycle -----------------------------------------------------
    async def start(self) -> None:
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45))
        self._running = True
        self._seed_state()
        self._poll_task = asyncio.create_task(
            self._poll_loop(), name=f"telegram-poll-{self.bridge.config.id}"
        )
        self._notify_task = asyncio.create_task(
            self._notify_loop(), name=f"telegram-notify-{self.bridge.config.id}"
        )
        log.info(
            "[%s] Telegram bot started (%d chat(s), token …%s%s)",
            self.bridge.config.id,
            len(self.chat_ids),
            self.token[-4:] if len(self.token) > 4 else "",
            f", proxy {self.proxy}" if self.proxy else "",
        )

    async def stop(self) -> None:
        self._running = False
        for task in (self._poll_task, self._notify_task):
            if task is not None:
                task.cancel()
        for task in (self._poll_task, self._notify_task):
            if task is not None:
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        self._poll_task = None
        self._notify_task = None
        if self.session is not None:
            await self.session.close()
            self.session = None

    def _seed_state(self) -> None:
        s = self.bridge.s
        self._last_state = s.print_state
        self._last_kobra = s.kobra_state
        self._last_connected = s.connected
        self._last_filename = s.filename or ""
        self._active_notified = s.print_state in ("printing", "paused")

    # -- Telegram API --------------------------------------------------
    def _url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.token}/{method}"

    def _safe(self, text: Any) -> str:
        value = str(text)
        if self.token:
            value = value.replace(self.token, "***")
        return value

    def _proxy_kwargs(self) -> dict[str, Any]:
        if not self.proxy:
            return {}
        return {"proxy": self.proxy, "proxy_auth": self.proxy_auth}

    async def _api(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        files: dict[str, tuple[str, bytes, str]] | None = None,
    ) -> dict[str, Any]:
        if self.session is None:
            raise RuntimeError("Telegram session is not started")
        url = self._url(method)
        proxy_kwargs = self._proxy_kwargs()
        if files:
            form = aiohttp.FormData()
            for key, value in (payload or {}).items():
                form.add_field(key, str(value))
            for key, (filename, data, content_type) in files.items():
                form.add_field(key, data, filename=filename, content_type=content_type)
            async with self.session.post(url, data=form, **proxy_kwargs) as r:
                try:
                    result = await r.json(content_type=None)
                except Exception:  # noqa: BLE001
                    result = {"ok": False, "description": f"HTTP {r.status}"}
        else:
            async with self.session.post(url, json=payload or {}, **proxy_kwargs) as r:
                try:
                    result = await r.json(content_type=None)
                except Exception:  # noqa: BLE001
                    result = {"ok": False, "description": f"HTTP {r.status}"}
        if not isinstance(result, dict) or not result.get("ok"):
            description = (
                result.get("description") if isinstance(result, dict) else "bad response"
            ) or "request failed"
            raise RuntimeError(f"Telegram {method}: {description}")
        return result

    async def send_message(self, chat_id: int, text: str) -> None:
        await self._api("sendMessage", {"chat_id": chat_id, "text": text})

    async def _notify(self, text: str, enabled: bool = True) -> None:
        if not enabled or not self.chat_ids:
            return
        for chat_id in self.chat_ids:
            try:
                await self.send_message(chat_id, text)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.debug(
                    "[%s] Telegram sendMessage failed: %s",
                    self.bridge.config.id,
                    self._safe(e),
                )

    # -- long polling --------------------------------------------------
    async def _poll_loop(self) -> None:
        while self._running:
            try:
                assert self.session is not None
                params = {
                    "timeout": 20,
                    "offset": self._offset,
                    "allowed_updates": json.dumps(["message", "callback_query"]),
                }
                async with self.session.get(
                    self._url("getUpdates"),
                    params=params,
                    timeout=aiohttp.ClientTimeout(total=35),
                    **self._proxy_kwargs(),
                ) as r:
                    status = r.status
                    try:
                        data = await r.json(content_type=None)
                    except Exception:  # noqa: BLE001
                        data = None
                if not isinstance(data, dict) or not data.get("ok"):
                    description = (
                        data.get("description") if isinstance(data, dict) else None
                    ) or f"HTTP {status}"
                    raise RuntimeError(f"Telegram getUpdates: {description}")
                self._poll_error_logged = False
                for upd in data.get("result") or []:
                    if not isinstance(upd, dict):
                        continue
                    try:
                        self._offset = max(self._offset, int(upd.get("update_id", 0)) + 1)
                    except (TypeError, ValueError):
                        pass
                    try:
                        await self._handle_update(upd)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:  # noqa: BLE001
                        log.warning(
                            "[%s] Telegram update failed: %s",
                            self.bridge.config.id,
                            self._safe(e),
                        )
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                if not self._poll_error_logged:
                    self._poll_error_logged = True
                    log.warning(
                        "[%s] Telegram polling error: %s",
                        self.bridge.config.id,
                        self._safe(e),
                    )
                await asyncio.sleep(5)

    # -- updates / commands --------------------------------------------
    async def _handle_update(self, update: dict[str, Any]) -> None:
        message = update.get("message")
        if isinstance(message, dict):
            chat_id = ((message.get("chat") or {}).get("id"))
            if chat_id not in self.chat_ids:
                return
            text = str(message.get("text") or "").strip()
            if not text.startswith("/"):
                return
            command = text.split()[0][1:].split("@", 1)[0].lower()
            await self._handle_command(int(chat_id), command)
            return
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            chat_id = ((callback.get("message") or {}).get("chat") or {}).get("id")
            if chat_id not in self.chat_ids:
                return
            await self._handle_callback(int(chat_id), callback)

    async def _handle_command(self, chat_id: int, command: str) -> None:
        if command in ("start", "help"):
            await self.send_message(chat_id, HELP_TEXT)
            return
        if command == "status":
            await self.send_message(chat_id, self.status_text())
            return
        if command == "pause":
            if self.bridge.s.print_state != "printing":
                await self.send_message(chat_id, "Печать сейчас не идёт.")
                return
            try:
                await self.bridge.pause()
                await self.send_message(chat_id, "Команда паузы отправлена.")
            except Exception as e:  # noqa: BLE001
                await self.send_message(chat_id, f"Не удалось поставить паузу: {e}")
            return
        if command == "resume":
            if self.bridge.s.print_state != "paused":
                await self.send_message(chat_id, "Печать не на паузе.")
                return
            try:
                await self.bridge.resume()
                await self.send_message(chat_id, "Команда продолжения отправлена.")
            except Exception as e:  # noqa: BLE001
                await self.send_message(chat_id, f"Не удалось продолжить печать: {e}")
            return
        if command == "cancel":
            filename = self.bridge.s.filename
            prompt = "Отменить печать" + (f" {filename}" if filename else "") + "?"
            markup = {
                "inline_keyboard": [
                    [
                        {"text": "Да, отменить", "callback_data": "cancel:yes"},
                        {"text": "Нет", "callback_data": "cancel:no"},
                    ]
                ]
            }
            try:
                await self._api(
                    "sendMessage",
                    {"chat_id": chat_id, "text": prompt, "reply_markup": markup},
                )
            except Exception as e:  # noqa: BLE001
                await self.send_message(chat_id, f"Не удалось отправить запрос: {e}")
            return
        if command == "photo":
            await self._send_photo(chat_id)
            return
        await self.send_message(chat_id, "Неизвестная команда.\n\n" + HELP_TEXT)

    async def _send_photo(self, chat_id: int) -> None:
        s = self.bridge.s
        if not s.camera_url:
            await self.send_message(chat_id, "Камера не настроена на принтере.")
            return
        try:
            await self.bridge.ensure_camera()
        except Exception:  # noqa: BLE001
            pass
        snap = await camera.snapshot(s.camera_url, timeout=10.0)
        if not snap:
            await self.send_message(chat_id, "Камера недоступна (нет кадра).")
            return
        try:
            await self._api(
                "sendPhoto",
                {"chat_id": chat_id},
                files={"photo": ("snapshot.jpg", snap, "image/jpeg")},
            )
        except Exception as e:  # noqa: BLE001
            await self.send_message(chat_id, f"Не удалось отправить фото: {e}")

    async def _handle_callback(self, chat_id: int, callback: dict[str, Any]) -> None:
        data = str(callback.get("data") or "")
        callback_id = callback.get("id")
        message = callback.get("message") or {}
        message_id = message.get("message_id")
        try:
            if callback_id is not None:
                await self._api("answerCallbackQuery", {"callback_query_id": callback_id})
        except Exception:  # noqa: BLE001
            pass
        if data == "cancel:yes":
            if self.bridge.s.print_state in ("printing", "paused"):
                try:
                    await self.bridge.cancel()
                    text = "Отмена печати отправлена."
                except Exception as e:  # noqa: BLE001
                    text = f"Не удалось отменить печать: {e}"
            else:
                text = "Печать уже не идёт."
        elif data == "cancel:no":
            text = "Отмена отменена."
        else:
            return
        if message_id is not None:
            try:
                await self._api(
                    "editMessageText",
                    {"chat_id": chat_id, "message_id": message_id, "text": text},
                )
                return
            except Exception:  # noqa: BLE001
                pass
        await self.send_message(chat_id, text)

    def status_text(self) -> str:
        s = self.bridge.s
        names = {
            "standby": "ожидание",
            "printing": "печать",
            "paused": "пауза",
            "complete": "завершено",
            "error": "ошибка",
        }
        lines = [f"{s.printer_name}: {names.get(s.print_state, s.print_state)}"]
        if s.print_state in ("printing", "paused"):
            lines.append(f"Файл: {s.filename or '—'}")
            lines.append(f"Прогресс: {float(s.progress) * 100:.1f}%")
            if s.total_layers:
                lines.append(f"Слой: {s.curr_layer}/{s.total_layers}")
            if s.remain_time_sec:
                lines.append(f"Осталось: {_fmt_duration(s.remain_time_sec)}")
        lines.append(f"Сопло: {s.nozzle_temp:.0f} → {s.nozzle_target:.0f} °C")
        lines.append(f"Стол: {s.bed_temp:.0f} → {s.bed_target:.0f} °C")
        if s.position:
            lines.append(
                "Позиция: X %.1f, Y %.1f, Z %.1f"
                % (
                    float(s.position.get("x", 0.0)),
                    float(s.position.get("y", 0.0)),
                    float(s.position.get("z", 0.0)),
                )
            )
        if not s.connected:
            lines.append("Принтер недоступен" + (f": {s.connection_error}" if s.connection_error else ""))
        return "\n".join(lines)

    # -- notifications -------------------------------------------------
    async def _notify_loop(self) -> None:
        while self._running:
            try:
                await self._check_state()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.debug(
                    "[%s] Telegram notify error: %s",
                    self.bridge.config.id,
                    self._safe(e),
                )
            await asyncio.sleep(1.0)

    async def _check_state(self) -> None:
        s = self.bridge.s
        state = s.print_state
        kobra = s.kobra_state
        filename = s.filename or self._last_filename
        if s.filename:
            self._last_filename = s.filename

        if self._last_connected is not None and s.connected != self._last_connected:
            if s.connected:
                await self._notify("Связь с принтером восстановлена.", self.notify_error)
            else:
                reason = f" ({s.connection_error})" if s.connection_error else ""
                await self._notify(f"Принтер недоступен{reason}.", self.notify_error)
        self._last_connected = s.connected

        prev_state = self._last_state
        prev_kobra = self._last_kobra
        if prev_state is not None:
            if (
                kobra in TERMINAL_KOBRA_STATES
                and prev_kobra not in TERMINAL_KOBRA_STATES
                and (prev_state in ("printing", "paused") or self._active_notified)
            ):
                job = self.bridge.jobs.active_job() or (
                    self.bridge.jobs.jobs[-1] if self.bridge.jobs.jobs else {}
                )
                details: list[str] = []
                if job.get("duration_sec"):
                    details.append(f"Время: {_fmt_duration(float(job['duration_sec']))}")
                if job.get("filament_used"):
                    details.append(f"Филамент: {float(job['filament_used']):.0f} мм")
                suffix = ("\n" + "\n".join(details)) if details else ""
                if kobra == "finished":
                    await self._notify(
                        f"Печать завершена: {filename or '—'}{suffix}",
                        self.notify_finish,
                    )
                elif kobra == "failed":
                    await self._notify(
                        f"Ошибка печати: {filename or '—'}{suffix}",
                        self.notify_error,
                    )
                else:
                    await self._notify(
                        f"Печать отменена: {filename or '—'}{suffix}",
                        self.notify_finish,
                    )
                self._active_notified = False
                self._last_filename = ""
                filename = ""
            elif state == "printing":
                if prev_state == "paused":
                    await self._notify(
                        f"Печать продолжена: {filename or '—'}", self.notify_start
                    )
                    self._active_notified = True
                elif not self._active_notified and filename:
                    await self._notify(
                        f"Печать начата: {filename}", self.notify_start
                    )
                    self._active_notified = True
                elif not filename and not self._active_notified:
                    pass
            elif state == "paused" and prev_state != "paused":
                if not self._active_notified and filename:
                    await self._notify(f"Печать начата: {filename}", self.notify_start)
                    self._active_notified = True
                await self._notify(
                    f"Печать на паузе: {filename or '—'}", self.notify_pause
                )
        if kobra in TERMINAL_KOBRA_STATES and state not in ("printing", "paused"):
            self._active_notified = False
            if not s.filename:
                self._last_filename = ""
        self._last_state = state
        self._last_kobra = kobra
