"""
Soak test wrapper. Skipped in the normal run: it takes many minutes and starts a real
gunicorn server and PostgreSQL cluster. Run it with

    RUN_SOAK=1 SOAK_MINUTES=10 ./venv/bin/python -m pytest -q tests/soak -s

or call tests/soak/soak.py directly (see its docstring).
"""
import os
import sys

import pytest

pytestmark = [
    pytest.mark.skipif(os.environ.get("RUN_SOAK") != "1",
                       reason="soak test: set RUN_SOAK=1 (and SOAK_MINUTES) to run it"),
]

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def test_soak_no_leaks():
    import soak
    minutes = os.environ.get("SOAK_MINUTES", "10")
    assert soak.main(["--minutes", minutes]) == 0, "soak test found a leak; see the report above"
