"""Every module of the integration imports, and Home Assistant reports
nothing while they do (require HA test harness)."""

from __future__ import annotations

import importlib
import pkgutil

import pytest

pytest.importorskip("ha_harness")

import custom_components.bravia_tv_grpc as integration  # noqa: E402


def test_every_module_imports_without_a_report(ha_reports_while_collecting):
    """Home Assistant reports a deprecated constant when the module that
    imports it is first imported. Most modules are first imported while the
    test files are collected: conftest keeps those reports for this test. A
    module that no test file imports is first imported here, where the guard
    every test runs under sees the report."""
    for module in pkgutil.walk_packages(
        integration.__path__, integration.__name__ + "."
    ):
        importlib.import_module(module.name)
    assert not ha_reports_while_collecting, (
        "Home Assistant reported while the integration was imported:\n"
        + "\n".join(ha_reports_while_collecting)
    )
