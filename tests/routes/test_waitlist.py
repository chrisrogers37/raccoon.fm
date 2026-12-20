import time
from io import BytesIO
from types import SimpleNamespace

import limits.storage.memory as limit_memory

from raccoon.models.db import WaitlistEntry, WaitlistOperatorEmailOutbox, db


def test_public_waitlist_duplicate_acknowledgement(app, client):
    app.config["WTF_CSRF_ENABLED"] = True

    first = client.post("/api/waitlist", json={"email": " A@Example.Test "})
    second = client.post("/api/waitlist", json={"email": "a@example.test"})
    assert first.status_code == second.status_code == 202
    assert first.json == second.json == {"accepted": True, "success": True}
    with app.app_context():
        assert [entry.email for entry in db.session.scalars(db.select(WaitlistEntry))] == ["a@example.test"]
    review = app.test_cli_runner().invoke(args=["waitlist", "review"])
    assert review.exit_code == 0
    assert "a@example.test" in review.output


def test_waitlist_rejects_invalid_payloads_before_storage(app, client):
    assert client.post("/api/waitlist", json={"email": "a..b@example.test"}).status_code == 400
    assert client.post("/api/waitlist", json={"email": "a\ud800@example.test"}).status_code == 400
    assert client.post("/api/waitlist", data={"email": "a@example.test"}).status_code == 415
    assert client.post("/api/waitlist", json={"email": "a" * 1024}).status_code == 413
    assert client.post(
        "/api/waitlist", json={"email": "a@example.test"}, headers={"Origin": "https://elsewhere.test"}
    ).status_code == 403
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count()).select_from(WaitlistEntry)) == 0


def test_waitlist_checks_the_byte_after_the_chunked_body_limit(app, client):
    app.config.update(WAITLIST_OPERATOR_EMAIL="operator@example.test")

    def submit(email, size):
        body = ('{"email":"' + email + '"}').encode()
        return client.post(
            "/api/waitlist",
            content_type="application/json",
            environ_overrides={
                "CONTENT_LENGTH": "",
                "wsgi.input": BytesIO(body.ljust(size)),
                "wsgi.input_terminated": True,
            },
        )

    assert submit("exact@example.test", 1024).status_code == 202
    assert submit("oversize@example.test", 1025).status_code == 413
    _assert_intake_count(app, 1)


def test_ssr_waitlist_status_is_public_and_uncached(client):
    response = client.get("/api/waitlist")
    assert response.status_code == 200
    assert response.json == {"open": True, "success": True}
    assert response.headers["Cache-Control"] == "no-store"


def _submit(client, index, address="192.0.2.10"):
    return client.post(
        "/api/waitlist",
        json={"email": f"waitlist-{index}@example.test"},
        environ_overrides={"REMOTE_ADDR": address},
    ).status_code


def _assert_intake_count(app, expected):
    with app.app_context():
        for model in (WaitlistEntry, WaitlistOperatorEmailOutbox):
            assert db.session.scalar(db.select(db.func.count()).select_from(model)) == expected


def test_waitlist_per_ip_minute_exact_and_one_over(app, client):
    app.config.update(WAITLIST_OPERATOR_EMAIL="operator@example.test")
    for index in range(5):
        assert _submit(client, index) == 202
    assert _submit(client, 5) == 429
    _assert_intake_count(app, 5)


def test_waitlist_per_ip_day_exact_and_one_over(app, client, monkeypatch):
    app.config.update(WAITLIST_OPERATOR_EMAIL="operator@example.test")
    start = time.time()
    elapsed = 0
    monkeypatch.setattr(limit_memory, "time", SimpleNamespace(time=lambda: start + elapsed))

    for index in range(30):
        elapsed = (index // 5) * 60
        assert _submit(client, index) == 202
    elapsed += 60
    assert _submit(client, 30) == 429
    _assert_intake_count(app, 30)


def test_waitlist_global_hour_exact_and_one_over_across_addresses(app, client):
    app.config.update(WAITLIST_OPERATOR_EMAIL="operator@example.test")
    for index in range(300):
        assert _submit(client, index, f"192.0.2.{index // 5 + 1}") == 202
    assert _submit(client, 300, "192.0.2.61") == 429
    _assert_intake_count(app, 300)
