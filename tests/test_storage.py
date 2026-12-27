"""Saving to Home Assistant's storage: a failed write is logged, not raised
(require HA test harness)."""

from __future__ import annotations

import os

import pytest

pytest.importorskip("ha_harness")

from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers.storage import Store  # noqa: E402

from custom_components.bravia_tv_grpc import storage  # noqa: E402

_KEY = "bravia_tv_grpc.test"


async def test_save_writes(hass: HomeAssistant):
    assert await storage.async_save(Store(hass, 1, _KEY), {"a": 1})
    assert await Store(hass, 1, _KEY).async_load() == {"a": 1}


async def test_a_raised_write_error_is_logged(
    hass: HomeAssistant, storage_write_fails, caplog
):
    """Home Assistant 2027.1 and later: ``Store.async_save`` raises."""
    assert not await storage.async_save(Store(hass, 1, _KEY), {"a": 1})
    assert f"Could not save {_KEY}: disk full" in caplog.text


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root can write to a read-only directory",
)
async def test_a_disk_that_cannot_be_written(hass: HomeAssistant, caplog):
    """The real thing, on whichever Home Assistant is installed: the storage
    directory is read-only. Up to 2026.12 Home Assistant logs the failure
    itself, from 2027.1 it raises and the helper logs. Either way the caller
    goes on and the log names the store."""
    directory = hass.config.path(".storage")
    os.makedirs(directory, exist_ok=True)
    os.chmod(directory, 0o500)
    try:
        await storage.async_save(Store(hass, 1, _KEY), {"a": 1})
    finally:
        os.chmod(directory, 0o700)
    assert _KEY in caplog.text
    assert not os.path.exists(os.path.join(directory, _KEY))
