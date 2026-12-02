"""Workspace preference helpers shared by UI tests."""

from __future__ import annotations

import re


def set_ask_enabled(client, enabled: bool = True) -> None:
    """Ask is off by default; tests that exercise it turn it on first."""
    preferences = client.get("/api/preferences/workspace").json()
    response = client.put("/api/preferences/workspace", json=preferences | {"ask_enabled": enabled})
    assert response.status_code == 200
    assert response.json()["ask_enabled"] is enabled


def raw_edit_base(client, file_id: str = "r1") -> dict:
    """Read the same raw edit base as a first-time correction form."""
    response = client.get(f"/file/{file_id}/transcript-page", params={"view": "raw"})
    assert response.status_code == 200
    match = re.search(r'name="base_raw_version" value="([^"]+)"', response.text)
    assert match, response.text
    return {"base_revision": 0, "base_raw_version": match[1]}
