import os

import pytest


@pytest.fixture(autouse=True)
def _no_real_api(monkeypatch: pytest.MonkeyPatch) -> None:
    # Strip every credential and endpoint override so nothing in the suite can
    # reach the real API, even on a machine where these are set.
    for name in list(os.environ):
        if name.startswith(("ANTHROPIC_", "LLM_")):
            monkeypatch.delenv(name)
