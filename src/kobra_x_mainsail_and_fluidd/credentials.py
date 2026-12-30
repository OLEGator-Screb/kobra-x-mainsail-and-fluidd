"""Anycubic Kobra LAN credential recovery.

The printer exposes an unauthenticated HTTP API on port 18910 (LAN mode):
  GET  /info  -> {"token": "<32+ chars>"}
  POST /ctrl?ts=&nonce=&sign=&did=random
       sign = md5( md5(token[:16]) + str(ts) + nonce )
       -> {"code": 200, "data": {"token": "<iv>", "info": "<AES-128-CBC base64>"}}
The AES key is token[16:32], the IV is data.token, and the plaintext contains
the MQTT username/password plus deviceId/modeId used on port 9883.
"""

from __future__ import annotations

import base64
import hashlib
import json
import random
import string
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from . import __version__

CTRL_LIMIT_REACHED = 19002
ALPHABET = string.ascii_letters + string.digits


class KobraCredentialError(RuntimeError):
    pass


class CtrlLimitReached(KobraCredentialError):
    pass


@dataclass
class FetchedCredentials:
    printer_ip: str
    username: str
    password: str
    device_id: str
    mode_id: str
    model: str


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def generate_signature(token: str, ts: int, nonce: str) -> str:
    """sign = md5(md5(token[:16]) + str(ts) + nonce)."""
    return _md5(_md5(token[:16]) + str(ts) + nonce)


def decrypt_info(encrypted_b64: str, key: str, iv: str) -> dict[str, Any]:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    key_b = key.encode("utf-8")
    iv_b = iv.encode("utf-8")
    if len(key_b) != 16 or len(iv_b) != 16:
        raise KobraCredentialError(
            f"Unexpected AES key/iv length ({len(key_b)}/{len(iv_b)}), expected 16/16"
        )
    cipher = Cipher(algorithms.AES(key_b), modes.CBC(iv_b))
    dec = cipher.decryptor()
    raw = dec.update(base64.b64decode(encrypted_b64)) + dec.finalize()
    # Strip PKCS#7 padding ourselves to be tolerant.
    if raw:
        pad = raw[-1]
        if 1 <= pad <= 16 and raw[-pad:] == bytes([pad]) * pad:
            raw = raw[:-pad]
    try:
        value = json.loads(raw.decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        raise KobraCredentialError(f"Cannot decode /ctrl info payload: {e}") from e
    if not isinstance(value, dict):
        raise KobraCredentialError("Unexpected /ctrl info payload (not an object)")
    return value


def _random_nonce(length: int = 6) -> str:
    return "".join(random.choice(ALPHABET) for _ in range(length))


def _request_json(url: str, method: str, timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        method=method,
        headers={"User-Agent": f"kobra-x-mainsail-and-fluidd/{__version__}", "Accept": "application/json"},
        data=b"" if method == "POST" else None,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            status = resp.status
    except urllib.error.HTTPError as e:
        raise KobraCredentialError(f"HTTP {e.code} on {url}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise KobraCredentialError(f"Cannot reach {url}: {e}") from e
    try:
        parsed = json.loads(body.decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        raise KobraCredentialError(f"Invalid JSON from {url}: {body[:120]!r}") from e
    if not isinstance(parsed, dict):
        raise KobraCredentialError(f"Invalid response from {url}")
    if status >= 400:
        raise KobraCredentialError(f"HTTP {status} on {url}")
    return parsed


def fetch_printer_credentials(
    ip: str,
    port: int = 18910,
    timeout: float = 10.0,
) -> FetchedCredentials:
    """Discover MQTT credentials for a Kobra printer in LAN mode."""
    base = f"http://{ip}:{port}"
    info = _request_json(f"{base}/info", "GET", timeout)
    token = info.get("token")
    if not isinstance(token, str) or len(token) < 32:
        raise KobraCredentialError(
            "Invalid /info response (missing token). Is LAN mode enabled in the printer settings?"
        )
    ts = int(time.time() * 1000)
    nonce = _random_nonce()
    sign = generate_signature(token, ts, nonce)
    params = urllib.parse.urlencode({"ts": str(ts), "nonce": nonce, "sign": sign, "did": "random"})
    ctrl = _request_json(f"{base}/ctrl?{params}", "POST", timeout)
    code = _int_or_none(ctrl.get("code"))
    if code == CTRL_LIMIT_REACHED:
        raise CtrlLimitReached(
            "Printer connection limit reached (code 19002). Close Anycubic Slicer/phone app connections and retry."
        )
    if code is not None and code != 200:
        raise KobraCredentialError(f"/ctrl refused with code {code}")
    data = ctrl.get("data") or {}
    encrypted = data.get("info")
    ctrl_token = data.get("token")
    if not isinstance(encrypted, str) or not isinstance(ctrl_token, str):
        raise KobraCredentialError("Invalid /ctrl response (missing encrypted info)")
    result = decrypt_info(encrypted, token[16:32], ctrl_token)
    if result.get("error"):
        raise KobraCredentialError(f"Printer returned an error: {result['error']}")
    mode_id = result.get("modeId")
    device_id = result.get("deviceId")
    if not mode_id or not device_id:
        raise KobraCredentialError("Invalid /ctrl response (missing modeId or deviceId)")
    return FetchedCredentials(
        printer_ip=str(result.get("ip") or ip),
        username=str(result.get("username") or ""),
        password=str(result.get("password") or ""),
        device_id=str(device_id),
        mode_id=str(mode_id),
        model=str(result.get("modelName") or "Anycubic Kobra"),
    )


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
