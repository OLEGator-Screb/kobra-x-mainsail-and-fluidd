import asyncio
import base64

import pytest

from kobra_x_mainsail_and_fluidd.credentials import (
    decrypt_info,
    fetch_printer_credentials,
    generate_signature,
)
from kobra_x_mainsail_and_fluidd.fake_printer import FakeKobraPrinter, _encrypt_info


def test_signature_matches_md5_chain():
    token = "0123456789abcdef" + "fedcba9876543210"
    sig = generate_signature(token, 1700000000000, "AbC123")
    assert len(sig) == 32
    assert sig == generate_signature(token, 1700000000000, "AbC123")
    assert sig != generate_signature(token, 1700000000001, "AbC123")


def test_decrypt_info_roundtrip():
    token = "0123456789abcdef" + "fedcba9876543210"
    identity = {
        "ip": "192.168.1.50",
        "username": "u",
        "password": "p",
        "deviceId": "dev",
        "modeId": "20028",
        "modelName": "Anycubic Kobra 4",
    }
    iv, enc = _encrypt_info(identity, token[16:32])
    assert decrypt_info(enc, token[16:32], iv) == identity


@pytest.mark.asyncio
async def test_fetch_credentials_from_fake_printer():
    fake = FakeKobraPrinter(http_port=0, mqtt_port=0)
    await fake.start()
    try:
        creds = await asyncio.to_thread(fetch_printer_credentials, "127.0.0.1", fake.http_port, 3.0)
    finally:
        await fake.stop()
    assert creds.username == "fake-user"
    assert creds.password == "fake-password"
    assert creds.device_id == "fake-printer"
    assert creds.mode_id == "20028"
    assert "Kobra 4" in creds.model
