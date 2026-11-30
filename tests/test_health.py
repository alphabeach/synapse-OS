"""Unauthenticated health probe for Fly.io."""
import sqlite3

import app.server as server


def test_health_reports_ok(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_reports_503_when_db_is_unavailable(client, monkeypatch):
    def unavailable():
        raise sqlite3.OperationalError("database unavailable")

    monkeypatch.setattr(server.db, "get_conn", unavailable)
    response = client.get("/health")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
