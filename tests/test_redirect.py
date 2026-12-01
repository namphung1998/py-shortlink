import json
from datetime import timedelta

import pytest

INSERT_EXPIRING = (
    "INSERT INTO links (id, code, long_url, expires_at) "
    "VALUES ($1, $2, 'https://example.com/e', now() + $3)"
)


async def test_redirect_302(client):
    code = (await client.post("/api/urls", json={"url": "https://example.com/x"})).json()["code"]
    r = await client.get(f"/{code}")
    assert r.status_code == 302
    assert r.headers["location"] == "https://example.com/x"


async def test_unknown_404(client):
    r = await client.get("/nope123")
    assert r.status_code == 404
    assert r.json() == {"detail": "link not found"}


async def test_expired_410(client, pool):
    await pool.execute(INSERT_EXPIRING, 1, "exp0001", timedelta(minutes=-1))
    r = await client.get("/exp0001")
    assert r.status_code == 410
    assert r.json() == {"detail": "link expired"}


async def test_not_yet_expired_302(client, pool):
    await pool.execute(INSERT_EXPIRING, 1, "exp0002", timedelta(hours=1))
    r = await client.get("/exp0002")
    assert r.status_code == 302
    assert r.headers["location"] == "https://example.com/e"


@pytest.mark.parametrize("path", ["/favicon.ico", "/abc!", "/a%20b", "/" + "x" * 200, "/a%00b"])
async def test_odd_paths_404(client, path):
    assert (await client.get(path)).status_code == 404


async def test_health_200(client):
    r = await client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


async def test_health_503_when_db_down(client, app, capsys):
    await app.state.pool.close()
    capsys.readouterr()
    r = await client.get("/health")
    assert r.status_code == 503
    assert r.json() == {"status": "db unavailable"}
    lines = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]
    unavailable = [line for line in lines if line["event"] == "health_db_unavailable"]
    assert len(unavailable) == 1
    assert unavailable[0]["level"] == "error"
    assert unavailable[0]["request_id"]
    assert unavailable[0]["exc_type"] == "InterfaceError"
