"""Bluetooth 機器の「音を出せるか」の判定。

値は Pi の ``bluetoothctl info`` で実際に見えたもの（2026-10-15）。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi import HTTPException

from kotone import bluetooth
from kotone.api.bluetooth import _guard
from kotone.bluetooth import A2DP_SINK_UUID, BluetoothError, BluetoothManager, _to_device


@dataclass
class Variant:
    """dbus_fast の Variant の代わり（Windows の開発環境には dbus_fast が無い）。"""

    signature: str
    value: Any


def _props(**kwargs) -> dict:
    return {"Address": Variant("s", "BC:3E:0B:35:5C:61"), **kwargs}


def test_audio_by_a2dp_sink_uuid() -> None:
    """A2DP Sink を広告している機器（JBL Tour Pro 3 など）。"""
    device = _to_device(_props(
        Class=Variant("u", 0x00244404),
        UUIDs=Variant("as", [A2DP_SINK_UUID]),
    ))
    assert device.audio


def test_audio_by_class_without_uuids() -> None:
    """探索の応答に UUID を載せない機器（Technics EAH-AZ100）。種別で判定する。"""
    device = _to_device(_props(
        Name=Variant("s", "Technics EAH-AZ100"),
        Class=Variant("u", 0x00240404),
    ))
    assert device.audio
    assert not device.paired


def test_not_audio_without_class_or_uuid() -> None:
    """種別も A2DP Sink も無い機器（BLE だけのタグ・充電器など）は隠す。"""
    device = _to_device(_props(
        UUIDs=Variant("as", ["0000ff09-0000-1000-8000-00805f9b34fb"]),
    ))
    assert not device.audio


def test_not_audio_for_other_major_class() -> None:
    """大分類が Audio/Video 以外（ここでは Phone）なら音を出せる機器とみなさない。"""
    device = _to_device(_props(Class=Variant("u", 0x005A020C)))
    assert not device.audio


class _FakeBus:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *_exc: object) -> None:
        return None


def test_set_powered_failure_is_user_error(monkeypatch) -> None:
    """チップが止まると BlueZ は D-Bus エラーで断る。利用者向けの文言にして返す。"""

    async def adapter(_bus):
        return "/org/bluez/hci0"

    async def refuse(*_args):
        raise RuntimeError("Authentication Failed")

    monkeypatch.setattr(bluetooth, "_bus", _FakeBus)
    monkeypatch.setattr(bluetooth, "_require_adapter", adapter)
    monkeypatch.setattr(bluetooth, "_set", refuse)

    with pytest.raises(BluetoothError, match="Authentication Failed"):
        asyncio.run(BluetoothManager().set_powered(True))


def test_guard_turns_unexpected_errors_into_http_errors() -> None:
    """想定外の失敗を Internal Server Error にしない。"""

    async def fail():
        raise RuntimeError("Not Ready")

    with pytest.raises(HTTPException) as caught:
        asyncio.run(_guard(fail()))
    assert caught.value.status_code == 502
    assert "Not Ready" in caught.value.detail


def test_trusted_without_link_key_is_registered() -> None:
    """チップの復旧後の Pi の状態（2026-11-20 の bluetoothctl info）。

    リンクキーが無く ``Paired: no`` でも、信頼済みなら登録済みとして扱う。
    そうしないと「近くの機器」に並び、削除できない。
    """
    device = _to_device(_props(
        Name=Variant("s", "Technics EAH-AZ100"),
        Class=Variant("u", 0x00240404),
        Paired=Variant("b", False),
        Bonded=Variant("b", False),
        Trusted=Variant("b", True),
    ))
    assert not device.paired
    assert device.registered
    assert device.as_dict()["registered"] is True


def test_discovered_device_is_not_registered() -> None:
    """探索で見つかっただけの機器は登録済みではない。"""
    device = _to_device(_props(Class=Variant("u", 0x00240404)))
    assert not device.registered


def test_forget_removes_device_from_adapter(monkeypatch) -> None:
    """登録の削除は、アダプタの RemoveDevice に機器のパスを渡す。"""
    calls = []

    async def adapter(_bus):
        return "/org/bluez/hci0"

    async def device_path(_bus, address):
        assert address == "BC:3E:0B:35:5C:61"
        return "/org/bluez/hci0/dev_BC_3E_0B_35_5C_61"

    async def call(_bus, path, iface, method, signature=None, value=None, **_kw):
        calls.append((path, iface, method, signature, value))

    monkeypatch.setattr(bluetooth, "_bus", _FakeBus)
    monkeypatch.setattr(bluetooth, "_require_adapter", adapter)
    monkeypatch.setattr(bluetooth, "_device_path", device_path)
    monkeypatch.setattr(bluetooth, "_call", call)

    asyncio.run(BluetoothManager().forget("BC:3E:0B:35:5C:61"))
    assert calls == [(
        "/org/bluez/hci0", bluetooth.ADAPTER_IFACE, "RemoveDevice", "o",
        "/org/bluez/hci0/dev_BC_3E_0B_35_5C_61",
    )]
