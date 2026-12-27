"""Saving to Home Assistant's storage where a failed write must not stop the caller."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)


async def async_save(store: Store[dict[str, Any]], data: dict[str, Any]) -> bool:
    """Save ``data``; False when it could not be written.

    What the integration keeps in a store it also holds in memory, so a write
    that fails (a full or read-only disk) costs the next start, not the
    running one. Until 2026.12 Home Assistant logged such a failure itself and
    went on. From 2027.1 ``Store.async_save`` raises it, which would turn a
    disk problem into a TV that fails to connect or a dashboard that fails to
    open.
    """
    try:
        await store.async_save(data)
    except HomeAssistantError as err:
        _LOGGER.error("Could not save %s: %s", store.key, err)
        return False
    return True
