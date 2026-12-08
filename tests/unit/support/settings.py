"""Settings a unit test changes for its own duration."""

from __future__ import annotations

import pytest

from aion.core.settings import ApiSettings


def use_api_http_url(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    """Make ``ApiSettings.http_url`` answer ``url`` until the test ends.

    The property, not the ``_http_url`` value it caches, is replaced: that
    value is a pydantic private attribute, kept outside the instance
    ``__dict__``, and ``monkeypatch`` cannot restore it - its undo deletes the
    attribute, and every later read of ``http_url`` in the process fails.
    """
    monkeypatch.setattr(ApiSettings, "http_url", property(lambda _settings: url))
