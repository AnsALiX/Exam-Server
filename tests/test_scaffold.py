"""Scaffold checks: every module imports and documents its owner and design.

These say nothing about behaviour. Real tests arrive with each implementation.
"""

import importlib

import pytest

MODULES = [
    "protocol",
    "session",
    "store",
    "server_async",
    "server_threaded",
    "server_pool",
    "limits",
    "metrics",
    "loadgen",
    "experiments",
    "analysis",
]


@pytest.mark.parametrize("name", MODULES)
def test_module_imports_and_has_design_header(name):
    doc = importlib.import_module(name).__doc__ or ""
    assert "Owner: Member" in doc
    assert "Design\n------" in doc
