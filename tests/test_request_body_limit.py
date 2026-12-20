"""Request body limits.

Werkzeug leaves every body to MAX_CONTENT_LENGTH. The app-wide CSRF check
parses the form of every POST before any auth check, so a form body is held to
the smaller MAX_FORM_MEMORY_SIZE (raccoon.BoundedRequest), and any other body
to MAX_CONTENT_LENGTH, which the Workshop's JSON has to fit.
"""

import json
from pathlib import Path

import pytest
from flask import request
from werkzeug.exceptions import RequestEntityTooLarge

# One track as the Workshop's preview shuffle sends it, with long metadata.
TRACK = json.loads((Path(__file__).parent / "fixtures" / "workshop_preview_track.json").read_text())


@pytest.fixture
def client(app):
    app.config["WTF_CSRF_ENABLED"] = True  # as in production; TestConfig turns it off
    return app.test_client()


@pytest.mark.parametrize("content_type, accept", [
    ("application/x-www-form-urlencoded", "text/html"),
    ("application/x-www-form-urlencoded", "application/json"),
    ("multipart/form-data", "text/html"),
])
def test_a_form_over_the_form_limit_is_refused_before_it_is_parsed(app, client, content_type, accept):
    """Parsed, it would be a 400 for its missing CSRF token."""
    form = {"a": "x" * app.config["MAX_FORM_MEMORY_SIZE"]}

    response = client.post("/logout", data=form, content_type=content_type, headers={"Accept": accept})

    assert response.status_code == 413
    assert response.content_type.startswith("application/json")
    assert response.headers["Cache-Control"] == "no-store"
    assert response.get_json() == {
        "success": False,
        "category": "error",
        "error_code": "request_too_large",
        "message": "That request is too large.",
    }


def test_the_largest_workshop_body_is_read(app):
    """The preview shuffle sends a full object per track: 10,000 long-titled ones."""
    body = json.dumps({"algorithm": "BasicShuffle", "tracks": [TRACK] * 10_000})
    assert len(body) > app.config["MAX_FORM_MEMORY_SIZE"]  # so the form limit would refuse it

    with app.test_request_context("/", method="POST", data=body, content_type="application/json"):
        assert len(request.get_json()["tracks"]) == 10_000


def test_any_body_over_the_general_limit_is_refused(app):
    body = b'"' + b"x" * app.config["MAX_CONTENT_LENGTH"] + b'"'

    with app.test_request_context("/", method="POST", data=body, content_type="application/json"):
        with pytest.raises(RequestEntityTooLarge):
            request.get_json()


def test_with_no_form_limit_a_form_is_held_to_the_general_one(app):
    app.config["MAX_FORM_MEMORY_SIZE"] = None
    body = b"a=" + b"x" * app.config["MAX_CONTENT_LENGTH"]

    with app.test_request_context("/", method="POST", data=body, content_type="application/x-www-form-urlencoded"):
        with pytest.raises(RequestEntityTooLarge):
            request.form.get("a")


def test_a_view_can_still_set_its_own_limit(app):
    with app.test_request_context("/", method="POST", data=b"[1, 2]", content_type="application/json"):
        request.max_content_length = 3

        with pytest.raises(RequestEntityTooLarge):
            request.get_json()
