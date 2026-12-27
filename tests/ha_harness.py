"""Home Assistant's test helpers, from whichever test package is installed.

Home Assistant publishes its own test package, ``pytest-homeassistant``, with
every release from 2026.11 on. Older releases, the oldest supported one among
them, have the community's ``pytest-homeassistant-custom-component`` instead.
Both carry the same helpers, and an environment holds one of the two
(``tools/test_env.sh``).

Without either, importing this module raises ``ImportError``. The Home
Assistant test files start with ``pytest.importorskip("ha_harness")``, which
turns that into a skip, so the pure tests still run on any Python.
"""

from __future__ import annotations

try:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        async_fire_time_changed,
    )
except ImportError:
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_fire_time_changed,
    )

__all__ = ["MockConfigEntry", "async_fire_time_changed"]
