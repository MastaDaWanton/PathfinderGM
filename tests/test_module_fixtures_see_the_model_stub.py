"""A module-scoped fixture that fetches the table must get the table, whatever Ollama does.

The flake this prevents: under `pytest -n 20`, test_bench_ui.py (2026-11-25) and
test_forge_ui.py (2026-11-26) failed with "the table has no #bench layer" / "no #forge
layer" and passed when run alone. Their `table_html` fixtures are module-scoped, and pytest
builds those before any function-scoped fixture — so they ran ahead of the conftest's
function-level stub of `gm.client.probe` and asked the real Ollama. With Ollama busy the
3 s probe timed out, `/play/` redirected to `/?setup=1`, and the fixture held an empty
body for the whole module. The stub is now also held at session scope.
"""
from __future__ import annotations

import urllib.request

import pytest
from django.test import Client


@pytest.fixture(scope="module")
def table_with_ollama_timing_out():
    # Every real HTTP call times out, as a loaded Ollama did. Patched at the urllib level,
    # under `probe`, so only the real probe sees it and the stub does not.
    with pytest.MonkeyPatch.context() as mp:
        def busy(*_a, **_kw):
            raise TimeoutError("timed out (simulated busy Ollama)")
        mp.setattr(urllib.request, "urlopen", busy)
        yield Client().get("/play/")


def test_a_module_fixture_gets_the_table_not_the_setup_redirect(table_with_ollama_timing_out):
    r = table_with_ollama_timing_out
    assert r.status_code == 200, f"/play/ answered {r.status_code} -> {r.get('Location')}"
    assert 'id="bench"' in r.content.decode("utf-8")
