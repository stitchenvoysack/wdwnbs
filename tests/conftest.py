# free signals: https://194-242-56-10.sslip.io/m/gh
import pytest


@pytest.fixture(autouse=True)
def _no_shared_scout_cache(monkeypatch):
    """Tests must never read or write the real ~/.option_desk scout cache."""
    monkeypatch.setenv("OPTION_DESK_SCOUT_CACHE", "off")
