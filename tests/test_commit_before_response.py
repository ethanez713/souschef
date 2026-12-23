"""A saved change is durable before the browser hears about it.

A redirect that arrives before the commit sends the browser to a page that does not
have the change, and a serverless host may freeze the process before the commit runs.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session


def test_change_is_committed_before_the_response_starts(
    signed_in: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    commit = Session.commit

    def recording_commit(self: Session) -> None:
        commit(self)
        order.append("commit")

    async def recording_app(scope, receive, send):  # noqa: ANN001, ANN202
        async def recording_send(message):  # noqa: ANN001, ANN202
            if message["type"] == "http.response.start":
                order.append("response")
            await send(message)

        await signed_in.app(scope, receive, recording_send)

    monkeypatch.setattr(Session, "commit", recording_commit)
    client = TestClient(recording_app, base_url="http://127.0.0.1", follow_redirects=False)
    assert client.post("/settings/units", data={"unit_system": "metric"}).status_code == 303
    assert order == ["commit", "response"]
