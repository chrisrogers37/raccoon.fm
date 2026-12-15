import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from raccoon_cli import client, oauth, profiles  # noqa: E402


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(client.http.client, "HTTPSConnection", Mock(side_effect=AssertionError("no live API")))
    monkeypatch.setattr(oauth.webbrowser, "open", Mock(side_effect=AssertionError("no real browser")))
    monkeypatch.setattr(profiles, "_keyring", Mock(side_effect=AssertionError("no real secrets")))
