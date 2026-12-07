from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.server import browser_sessions as sessions
from src.server.config import AppSettings
from src.server.routes import auth


def test_mid_session_refresh_reuses_access_without_rewriting_cookie(tmp_path, monkeypatch):
    origin = "https://trading.example.test"
    headers = {"Origin": origin, "X-ATI-CSRF": "1"}
    settings = AppSettings(admin_username="fixture", admin_password="fixture-password",
        jwt_secret="fixture-key", browser_session_db_path=str(tmp_path / "sessions.sqlite"))
    app = FastAPI()
    app.state.settings = settings
    app.include_router(auth.compat_public_router)
    store = sessions.get_session_store(app)
    now = 2_000_000_000
    monkeypatch.setattr(sessions.time, "time", lambda: now)
    initial = store.create(settings)
    with TestClient(app, base_url=origin) as browser:
        browser.cookies.set(sessions.COOKIE_NAME, initial.refresh_token, domain="trading.example.test",
                            path=sessions.COOKIE_PATH)
        first = browser.post("/api/auth/refresh", headers=headers)
        assert first.status_code == 200 and "set-cookie" in first.headers
        child = browser.cookies.get(sessions.COOKIE_NAME)
        assert child != initial.refresh_token

        now += 12 * 60
        fresh_tab = browser.post("/api/auth/refresh", headers=headers)
        assert fresh_tab.status_code == 200 and "set-cookie" not in fresh_tab.headers
        assert fresh_tab.json()["access_token"] == first.json()["access_token"]
        assert browser.cookies.get(sessions.COOKIE_NAME) == child

        now += 3 * 60
        after_expiry = browser.post("/api/auth/refresh", headers=headers)
        assert after_expiry.status_code == 200 and "set-cookie" in after_expiry.headers
        assert browser.cookies.get(sessions.COOKIE_NAME) != child

        # Consumed credentials still fail outside the bounded retry window.
        now += sessions.GRACE_SECONDS
        replay = browser.post("/api/auth/refresh", headers={**headers, "Cookie": f"{sessions.COOKIE_NAME}={child}"})
        assert replay.status_code == 401 and "set-cookie" not in replay.headers
