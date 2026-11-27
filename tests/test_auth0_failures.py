from types import SimpleNamespace

from authlib.integrations.base_client.errors import OAuthError
from flask import Flask
from joserfc.errors import JoseError
import pytest
import requests

from portal.accounts import bp
from portal.core import Problem


@pytest.fixture
def callback_app():
    app = Flask(__name__)
    app.config.update(
        TESTING=True, SECRET_KEY="callback-test-secret",
        AUTH0_ORIGIN="https://unit-test.auth0.com", AUTH0_CLIENT_ID="test-client",
    )
    app.register_blueprint(bp)

    @app.errorhandler(Problem)
    def problem(error):
        return error.message, error.status

    return app


@pytest.mark.parametrize("error, status, message", [
    (requests.Timeout("private callback data"), 502, "temporarily unavailable"),
    (requests.ConnectionError("private callback data"), 502, "temporarily unavailable"),
    (OAuthError(error="invalid_grant", description="private callback data"), 401, "could not be verified"),
    (JoseError("private callback data"), 401, "could not be verified"),
    (ValueError("private callback data"), 401, "could not be verified"),
])
def test_callback_reports_failure_category_without_logging_secrets(callback_app, caplog, error, status, message):
    def authorize(**kwargs):
        raise error

    callback_app.extensions["auth0"] = SimpleNamespace(authorize_access_token=authorize)
    response = callback_app.test_client().get("/auth/callback", query_string={
        "code": "private-code", "state": "private-state",
    })
    assert response.status_code == status
    assert message in response.get_data(as_text=True)
    assert type(error).__name__ in caplog.text
    for private in ["private callback data", "private-code", "private-state"]:
        assert private not in caplog.text
        assert private not in response.get_data(as_text=True)


def test_callback_still_rejects_an_unexpected_audience(callback_app, caplog):
    callback_app.extensions["auth0"] = SimpleNamespace(authorize_access_token=lambda **kwargs: {
        "userinfo": {"aud": "another-client", "sub": "private-subject"},
    })
    response = callback_app.test_client().get("/auth/callback")
    assert response.status_code == 401
    assert "unexpected audience" in caplog.text
    assert "private-subject" not in caplog.text
