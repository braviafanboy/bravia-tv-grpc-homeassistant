"""Test bootstrap.

The wire-decode modules under ``custom_components/bravia_tv_grpc/grpc/`` are
pure (no Home Assistant, no grpcio) but use package-relative imports. Import
them under a synthetic package whose ``__path__`` points at that directory, so
tests can exercise them without pulling in the HA-dependent parent package.
"""

from __future__ import annotations

import importlib.util
import logging
from pathlib import Path
import sys
import types

_GRPC = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "bravia_tv_grpc"
    / "grpc"
)

if "btvgrpc" not in sys.modules:
    _pkg = types.ModuleType("btvgrpc")
    _pkg.__path__ = [str(_GRPC)]
    sys.modules["btvgrpc"] = _pkg


import pytest  # noqa: E402

# Without Home Assistant only the pure tier runs; the fixtures below that
# touch the integration package then step aside.
_HAS_HA = importlib.util.find_spec("homeassistant") is not None

if _HAS_HA:
    # With Home Assistant installed its test package has to be there too.
    # Without it every Home Assistant test file would skip (see ha_harness),
    # and a run that left most of the suite out would still pass.
    import ha_harness  # noqa: F401

# Loggers on which Home Assistant reports that an integration uses a
# deprecated or incorrect API, and the wordings it uses.
_HA_REPORT_MARKERS = (
    "custom integration 'bravia_tv_grpc'",
    "from bravia_tv_grpc",
    "by custom integration bravia_tv_grpc",
)


@pytest.fixture(autouse=True)
def _no_agent_probe(request):
    """Keep the HA-harness tests hermetic: the coordinator probes the TV's host
    for the HA TV Agent at start, which would hit the resolver. Tests that
    exercise the agent opt back in with the ``agent_probe`` marker."""
    if not _HAS_HA or request.node.get_closest_marker("agent_probe") is not None:
        yield
        return
    from unittest.mock import AsyncMock, patch

    with patch(
        "custom_components.bravia_tv_grpc.coordinator.BraviaTvCoordinator.async_start_agent",
        new=AsyncMock(return_value=None),
    ):
        yield


@pytest.fixture(autouse=True)
def _isolated_config_dir(request, tmp_path):
    """Give every Home Assistant test its own config directory.

    The harness's default one lives inside the installed test package; the
    integration writes picture profiles and stored schemas under the config
    directory, which would otherwise pile up there and leak between tests."""
    if _HAS_HA and "hass" in request.fixturenames:
        request.getfixturevalue("hass").config.config_dir = str(tmp_path)
    yield


def _is_ha_report(record: logging.LogRecord) -> bool:
    message = record.getMessage()
    return (
        record.name.startswith("homeassistant")
        and any(marker in message for marker in _HA_REPORT_MARKERS)
        and (
            record.name == "homeassistant.helpers.frame"
            or "deprecated" in message.lower()
        )
    )


def _ha_reports(caplog) -> list[str]:
    return [
        record.getMessage()
        for phase in ("setup", "call", "teardown")
        for record in caplog.get_records(phase)
        if _is_ha_report(record)
    ]


class _ReportsWhileCollecting(logging.Handler):
    """Keeps the reports Home Assistant logs before the first test runs.

    A deprecated name that a module imports is reported once, when the module
    is first imported. For nearly every module that is while pytest collects
    the test files, where no test and no fixture is there to see it.
    ``tests/test_imports.py`` fails on what is kept here."""

    def __init__(self) -> None:
        super().__init__()
        self.reports: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if _is_ha_report(record):
            self.reports.append(record.getMessage())


_collecting = _ReportsWhileCollecting()
if _HAS_HA:
    logging.getLogger("homeassistant").addHandler(_collecting)


def pytest_collection_finish(session):
    """From here on the tests' own log capture sees the reports."""
    logging.getLogger("homeassistant").removeHandler(_collecting)


@pytest.fixture
def ha_reports_while_collecting() -> list[str]:
    """What Home Assistant reported about this integration while the test
    files were collected, each report once."""
    return list(dict.fromkeys(_collecting.reports))


@pytest.fixture
def storage_write_fails():
    """Every write to the integration's stores fails, the way
    ``Store.async_save`` reports it from Home Assistant 2027.1: by raising.
    Home Assistant's own stores are left alone."""
    from unittest.mock import patch

    from homeassistant.helpers.storage import Store
    from homeassistant.util.file import WriteError

    real_save = Store.async_save

    async def save(store, data):
        if store.key.startswith("bravia_tv_grpc"):
            raise WriteError("disk full")
        await real_save(store, data)

    with patch.object(Store, "async_save", save):
        yield


@pytest.fixture(autouse=True)
def _no_ha_usage_reports(caplog):
    """Fail a test when Home Assistant reports that this integration uses a
    deprecated or incorrect API. HA only logs these, and the message names the
    HA version that will break, so turning them into failures catches a
    deprecation the day it appears.

    Covers the frame helper's "Detected that custom integration
    'bravia_tv_grpc' ..." reports and the deprecation helpers' "... was used
    from bravia_tv_grpc" / "... called by custom integration ..." messages
    (deprecated constants, functions and classes), in every test phase this
    fixture can see."""
    yield
    reports = _ha_reports(caplog)
    if reports:
        pytest.fail("Home Assistant reported:\n" + "\n".join(reports), pytrace=False)
