"""Pytest configuration of the Adecwatts MV2 driver's own test suite.

Two tiers, like the parent project:

* default       : pure software, runs anywhere: synthetic streams, the captures
                  of ``tests/data/``, a pty standing in for the port and a fake
                  web UI on 127.0.0.1. No serial device is ever opened.
* ``adecwatts`` : needs a real MV2 over USB; enabled with ``--run-adecwatts``
                  (and ``ADECWATTS_TEST_CONFIG``, see test_adecwatts_hardware.py).

The driver is imported the way monitoring imports it (``import adecwatts``):
the directory *containing* the package must be on ``sys.path``, and the package
directory must be called ``adecwatts`` (the submodule mount in monitoring, or a
clone made with ``git clone <url> adecwatts``).
"""

import sys
from pathlib import Path

import pytest

# .../<parent>/adecwatts/tests/conftest.py -> add <parent> so "import adecwatts"
# resolves to the package this suite lives in.
_PACKAGE_PARENT = str(Path(__file__).resolve().parents[2])
if _PACKAGE_PARENT not in sys.path:
    sys.path.insert(0, _PACKAGE_PARENT)


def pytest_addoption(parser):
    try:
        parser.addoption(
            "--run-adecwatts",
            action="store_true",
            default=False,
            help="run tests that require an Adecwatts MV2 over USB",
        )
    except ValueError:
        # An outer conftest (monitoring's) already registered the flag; collecting
        # both suites in one run must not fail on the duplicate.
        pass


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "adecwatts: requires an Adecwatts MV2 over USB (enable with --run-adecwatts)"
    )


def pytest_collection_modifyitems(config, items):
    if config.getoption("--run-adecwatts"):
        return
    skip = pytest.mark.skip(reason="needs --run-adecwatts (opt-in tier 'adecwatts')")
    for item in items:
        # Markers only: node names such as test_adecwatts_* also land in item.keywords.
        if item.get_closest_marker("adecwatts") is not None:
            item.add_marker(skip)
