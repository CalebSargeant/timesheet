"""The HTTP surface, end to end, with no network behind it.

The thing being proved here is the one that matters in a multi-user deployment:
no route hands over a week, a download or a setting without resolving the signed-in
account first, and none of them can be pointed at somebody else's."""
import importlib
import json
from datetime import date
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "week_2026-07-20.json").read_text(encoding="utf-8"))
KEY = "a-test-secret-key-long-enough-to-be-accepted"
ALICE = "github.com:1"
SECRET = "secret internal detail /path/to/file.py"
BOB = "github.com:2"


@pytest.fixture
def app(monkeypatch, tmp_path):
    """A freshly imported service with a temp store and no live collectors."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("SECRET_KEY", KEY)
    monkeypatch.setenv("TZ", "Europe/Amsterdam")
    monkeypatch.setenv("ACCESS_POLICY", "open")
    monkeypatch.setenv("PUBLIC_URL", "http://testserver")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_SECRET", "secret")

    from timesheet.service import main
    importlib.reload(main)
    monkeypatch.setattr(main, "_today", lambda _cfg: date(2026, 7, 22))
    monkeypatch.setattr(main, "_current_monday", lambda _cfg: date(2026, 7, 20))
    # No live pulls: the week comes from the captured fixture.
    from timesheet.pipeline import WeekBuild
    monkeypatch.setattr(main, "collect",
                        lambda monday, cfg, sources=None, llm=None, full=False:
                        WeekBuild(days=main.__dict__["_fixture_days"](cfg)))

    from datetime import datetime
    from zoneinfo import ZoneInfo

    from timesheet.collectors import normalize_activity, normalize_commits, normalize_meetings
    from timesheet.reconstruct import reconstruct_week

    def _fixture_days(cfg):
        tz = ZoneInfo(cfg.tz)
        ws = datetime(2026, 7, 20, tzinfo=tz)
        return reconstruct_week(
            normalize_meetings(FIXTURE["meetings"], cfg, tz),
            normalize_commits(FIXTURE["commits"], tz), ws, cfg,
            events=normalize_activity(FIXTURE["activity"], tz),
            now=datetime(2026, 7, 22, 18, 0, tzinfo=tz))

    main._fixture_days = _fixture_days
    return main


@pytest.fixture
def client(app):
    return TestClient(app.app)


def sign_in(app, client, uid=ALICE, login="alice", **settings):
    from timesheet.service import auth
    from timesheet.service.users import User, defaults
    s = defaults()
    s.update({"tz": "Europe/Amsterdam", **settings})
    app._store.save_user(User(id=uid, login=login, name=login.title(), settings=s))
    client.cookies.set(auth.COOKIE, auth.make_session(uid))
    return app._store.get_user(uid)


# --- the door --------------------------------------------------------------


def test_a_stranger_sees_the_landing_page_not_a_timesheet(client):
    page = client.get("/")
    assert page.status_code == 200
    assert "Sign in with GitHub" in page.text
    assert "TOTAL" not in page.text


def test_every_data_route_refuses_a_stranger(client):
    for path in ("/timesheet.xlsx", "/settings", "/connections", "/status"):
        assert client.get(path).status_code == 401, path


def test_a_forged_session_is_not_a_session(client):
    from timesheet.service import auth
    client.cookies.set(auth.COOKIE, "made.up")
    assert client.get("/settings").status_code == 401


def test_a_session_for_a_deleted_account_is_not_a_session(app, client):
    from timesheet.service import auth
    client.cookies.set(auth.COOKIE, auth.make_session("github.com:999"))
    assert client.get("/settings").status_code == 401


def test_the_landing_page_says_so_when_oauth_is_unconfigured(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SECRET_KEY", KEY)
    monkeypatch.delenv("GITHUB_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("GITHUB_OAUTH_CLIENT_SECRET", raising=False)
    from timesheet.service import main
    importlib.reload(main)
    page = TestClient(main.app).get("/")
    assert "no GitHub OAuth app configured" in page.text


def test_login_redirects_to_the_provider(client):
    r = client.get("/auth/login", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"].startswith("https://github.com/login/oauth/authorize?")


def test_a_callback_with_an_unsigned_state_is_refused(client):
    r = client.get("/auth/callback?code=x&state=forged", follow_redirects=False)
    assert r.status_code == 400
    assert "expired or was not issued here" in r.text


def test_a_failed_sign_in_does_not_show_the_internal_error(app, client, monkeypatch, caplog):
    from timesheet.service import auth
    def boom(provider, code):
        raise auth.AuthError(SECRET)
    monkeypatch.setattr(auth, "exchange", boom)
    r = client.get(f"/auth/callback?code=c&state={auth.make_state('/')}",
                   follow_redirects=False)
    assert r.status_code == 502
    assert "Sign-in could not be completed" in r.text
    assert SECRET not in r.text
    assert "Traceback" not in r.text
    assert "set-cookie" not in r.headers
    assert SECRET in caplog.text  # the real reason still reaches the server log


def test_a_refused_sign_in_does_not_show_the_internal_reason(app, client, monkeypatch, caplog):
    from timesheet.service import auth
    monkeypatch.setattr(auth, "exchange", lambda provider, code: {"access_token": "t"})
    monkeypatch.setattr(auth, "identify", lambda provider, token: ("1", "a@example.com", []))
    def deny(*args, **kwargs):
        raise auth.NotAllowed(SECRET)
    monkeypatch.setattr(auth, "upsert", deny)
    caplog.set_level("INFO")
    r = client.get(f"/auth/callback?code=c&state={auth.make_state('/')}",
                   follow_redirects=False)
    assert r.status_code == 403
    assert "not admitted to this deployment" in r.text
    assert SECRET not in r.text
    assert "Traceback" not in r.text
    assert "set-cookie" not in r.headers
    assert SECRET in caplog.text
    assert "Traceback" not in caplog.text  # a refusal is logged without a stack trace


def test_a_bad_ingest_body_does_not_echo_the_parser_error(app, client, monkeypatch, caplog):
    from starlette.requests import Request

    from timesheet.service import security
    async def boom(self):
        raise ValueError(SECRET)
    monkeypatch.setattr(Request, "json", boom)
    monkeypatch.setattr(app._store, "get_user", lambda user_id: object())
    caplog.set_level("WARNING")
    r = client.post("/api/ingest", content=b"{not json",
                    headers={"X-Account": ALICE,
                             "X-Ingest-Token": security.ingest_token(ALICE)})
    assert r.status_code == 400
    assert r.json()["detail"] == "invalid JSON"
    assert SECRET not in r.text
    assert "Traceback" not in r.text
    assert SECRET in caplog.text  # the real reason still reaches the server log


def test_a_failed_week_build_does_not_leak_the_exception(app, client, monkeypatch, caplog):
    from timesheet.service import users
    def boom(monday, cfg, sources):
        raise Exception(SECRET)
    monkeypatch.setattr(app, "collect", boom)
    user = users.User(id=ALICE, login="alice", name="Alice", settings=users.defaults())
    build = app._collect(user, None, date(2026, 7, 20), None)
    assert build.problems == ("could not build this week; see the server log",)
    assert SECRET not in " ".join(build.problems)
    assert SECRET in caplog.text


def test_a_connector_failure_on_the_connections_page_is_not_shown(
        app, client, monkeypatch, caplog):
    from timesheet.collectors import m365_mcp
    from timesheet.collectors.mcp_client import McpError, McpSession
    from timesheet.service import delivery
    secret = "SECRET-UPSTREAM-BODY /home/op/.cache/token"
    monkeypatch.setenv(delivery.CHAT_ENV, "true")

    def _down(session=None):
        raise McpError(secret)

    monkeypatch.setattr(m365_mcp, "granted_scopes", _down)
    sources = type("S", (), {"github": None,
                             "m365": McpSession(tokens={"refresh_token": "r"})})()
    monkeypatch.setattr(app, "_sources_for", lambda user: sources)
    sign_in(app, client, delivery_channel="chat", delivery_enabled=True)
    page = client.get("/connections")
    assert page.status_code == 200
    assert secret not in page.text
    assert "could not ask Microsoft" in page.text
    assert secret in caplog.text


def test_a_failed_microsoft_connect_redirect_does_not_carry_the_detail(
        app, client, monkeypatch, caplog):
    from timesheet.collectors.mcp_client import McpError
    from timesheet.service import mcp_connect
    secret = "SECRET-UPSTREAM-BODY /home/op/.cache/token"

    def _fail(store, uid):
        raise McpError(secret)

    monkeypatch.setattr(mcp_connect, "start", _fail)
    monkeypatch.setattr(app.crypto, "available", lambda: True)
    user = sign_in(app, client)
    csrf = app.auth.csrf_token(user.id)
    r = client.post("/connect/microsoft", data={"csrf": csrf}, follow_redirects=False)
    assert r.status_code in (302, 303)
    assert secret not in r.headers["location"]
    assert quote(app.MCP_FAILED, safe="") in r.headers["location"]
    assert secret in caplog.text


def test_an_auth_refusal_on_poll_shows_fixed_text_and_logs_the_detail(
        app, client, monkeypatch, caplog):
    from timesheet.collectors.mcp_client import McpAuthError
    from timesheet.service import mcp_connect
    secret = "SECRET-UPSTREAM-BODY /home/op/.cache/token"

    def _refused(store, uid):
        raise McpAuthError(secret)

    monkeypatch.setattr(mcp_connect, "finish", _refused)
    sign_in(app, client)
    r = client.get("/connect/microsoft/poll")
    assert secret not in r.text
    assert r.json()["error"] == app.MCP_AUTH_FAILED
    assert secret in caplog.text


# --- the timesheet ---------------------------------------------------------


def test_a_signed_in_account_sees_its_week(app, client):
    sign_in(app, client)
    page = client.get("/")
    assert page.status_code == 200
    assert "TOTAL" in page.text and "standup" in page.text.lower()
    assert "?period=last-week" in page.text
    assert 'type="date"' in page.text and 'name="from"' in page.text


def test_the_page_is_rendered_in_the_accounts_own_language(app, client):
    sign_in(app, client, locale="nl")
    assert "TOTAAL" in client.get("/").text
    assert "Deze week" in client.get("/").text


def test_a_custom_range_still_renders(app, client):
    sign_in(app, client)
    r = client.get("/?from=2026-07-20&to=2026-07-24")
    assert r.status_code == 200 and "TOTAL" in r.text


def test_the_download_is_a_real_workbook(app, client):
    sign_in(app, client)
    r = client.get("/timesheet.xlsx")
    assert r.status_code == 200 and r.content[:2] == b"PK"


# --- signed links ----------------------------------------------------------


def test_a_signed_link_opens_without_a_session(app, client):
    """A manager clicks a link in an email, having never signed in."""
    sign_in(app, client)
    from timesheet.service import security
    token = security.sign_download(ALICE, "timesheet.xlsx", 600)
    client.cookies.clear()
    r = client.get(f"/d/{ALICE}/{token}/timesheet.xlsx")
    assert r.status_code == 200 and r.content[:2] == b"PK"


def test_a_signed_link_cannot_be_pointed_at_another_account(app, client):
    """Without the account id inside the signature, one valid link plus a guessed
    id reads anybody's timesheet."""
    sign_in(app, client)
    sign_in(app, client, uid=BOB, login="bob")
    from timesheet.service import security
    token = security.sign_download(ALICE, "timesheet.xlsx", 600)
    client.cookies.clear()
    assert client.get(f"/d/{BOB}/{token}/timesheet.xlsx").status_code == 403


def test_an_expired_signed_link_is_refused(app, client):
    sign_in(app, client)
    from timesheet.service import security
    token = security.sign_download(ALICE, "timesheet.xlsx", -1)
    client.cookies.clear()
    assert client.get(f"/d/{ALICE}/{token}/timesheet.xlsx").status_code == 403


# --- settings --------------------------------------------------------------


def test_settings_save_and_come_back(app, client):
    user = sign_in(app, client)
    from timesheet.service import auth
    r = client.post("/settings", data={
        "csrf": auth.csrf_token(user.id), "locale": "nl", "tz": "Europe/Amsterdam",
        "day_start": "09:00", "manager_email": "boss@example.invalid",
        "delivery_channel": "email", "delivery_enabled": "1",
    }, follow_redirects=False)
    assert r.status_code == 303
    saved = app._store.get_user(ALICE)
    assert saved.settings["day_start"] == "09:00"
    assert saved.settings["manager_email"] == "boss@example.invalid"
    assert saved.settings["delivery_enabled"] is True


def test_an_unticked_checkbox_turns_the_setting_off(app, client):
    """A form post simply omits an unticked box. Read as 'missing, leave alone',
    nobody could ever switch delivery back off."""
    user = sign_in(app, client, delivery_enabled=True)
    from timesheet.service import auth
    client.post("/settings", data={"csrf": auth.csrf_token(user.id)},
                follow_redirects=False)
    assert app._store.get_user(ALICE).settings["delivery_enabled"] is False


def test_a_bad_value_is_reported_and_the_rest_is_kept(app, client):
    user = sign_in(app, client)
    from timesheet.service import auth
    r = client.post("/settings", data={
        "csrf": auth.csrf_token(user.id), "tz": "Nowhere/Nothing", "day_start": "09:15",
    })
    assert r.status_code == 400 and "not a known time zone" in r.text
    assert app._store.get_user(ALICE).settings["day_start"] == "09:15"


def test_a_post_without_a_csrf_token_is_refused(app, client):
    sign_in(app, client)
    assert client.post("/settings", data={"day_start": "09:00"}).status_code == 403


def test_another_accounts_csrf_token_is_refused(app, client):
    sign_in(app, client, uid=BOB, login="bob")
    sign_in(app, client)
    from timesheet.service import auth
    r = client.post("/settings", data={"csrf": auth.csrf_token(BOB), "day_start": "09:00"})
    assert r.status_code == 403


# --- connections -----------------------------------------------------------


def test_connections_reports_what_is_linked(app, client, monkeypatch):
    from timesheet.service import auth
    from timesheet.service.store import GITHUB
    sign_in(app, client)
    app._store.put_credential(ALICE, GITHUB, {"access_token": "gho_live"}, account="alice")
    monkeypatch.setattr(auth, "_get_json", lambda url, token: {"login": "alice"})
    page = client.get("/connections")
    assert page.status_code == 200
    assert "Connected as alice" in page.text
    assert "Sign in to GitHub again" not in page.text
    assert "Not connected" in page.text            # Microsoft


def test_connections_says_to_sign_in_again_when_github_refuses_the_token(
        app, client, monkeypatch):
    """The GitHub line used to be green unconditionally, so a token GitHub had
    stopped accepting looked exactly like a working one."""
    from timesheet.service import auth
    from timesheet.service.store import GITHUB
    sign_in(app, client)
    app._store.put_credential(ALICE, GITHUB, {"access_token": "gho_dead"}, account="alice")

    def _refused(url, token):
        raise auth.Rejected("GitHub no longer accepts this sign-in")

    monkeypatch.setattr(auth, "_get_json", _refused)
    page = client.get("/connections").text
    assert "Connected as alice" not in page
    assert "GitHub no longer accepts this sign-in" in page
    assert 'href="/auth/login?next=/connections"' in page


def test_signing_in_stores_the_refresh_token_too(app, client, monkeypatch):
    """Without it an expiring token leaves the account with no GitHub eight
    hours after signing in."""
    from timesheet.service import auth
    from timesheet.service.store import GITHUB
    monkeypatch.setattr(auth, "_post_json", lambda url, data, timeout=20: {
        "access_token": "ghu_a", "expires_in": 28800, "refresh_token": "ghr_a",
        "refresh_token_expires_in": 15811200, "token_type": "bearer"})
    monkeypatch.setattr(auth, "identify", lambda provider, token: (
        {"id": 1, "login": "alice", "name": "Alice"}, "a@x.invalid", []))
    r = client.get(f"/auth/callback?code=c&state={auth.make_state('/')}",
                   follow_redirects=False)
    assert r.status_code == 303
    stored = app._store.get_credential(ALICE, GITHUB)
    assert stored["access_token"] == "ghu_a" and stored["refresh_token"] == "ghr_a"
    assert stored["expires_at"] > 0


def test_connecting_microsoft_shows_a_code(app, client, monkeypatch):
    user = sign_in(app, client)
    from timesheet.collectors import mcp_client
    monkeypatch.setattr(mcp_client, "_post_form", lambda *_a: {
        "user_code": "ABC-123", "verification_uri": "https://microsoft.example.invalid",
        "device_code": "the-secret", "expires_in": 900, "interval": 5})
    from timesheet.service import auth
    r = client.post("/connect/microsoft", data={"csrf": auth.csrf_token(user.id)})
    assert r.status_code == 200
    assert "ABC-123" in r.text
    assert "the-secret" not in r.text              # the bearer secret never reaches a page


def test_polling_says_not_yet_while_the_human_has_not_finished(app, client, monkeypatch):
    user = sign_in(app, client)
    from timesheet.collectors import mcp_client
    monkeypatch.setattr(mcp_client, "_post_form", lambda *_a: {
        "user_code": "A", "verification_uri": "https://x.invalid",
        "device_code": "d", "expires_in": 900, "interval": 5})
    from timesheet.service import auth
    client.post("/connect/microsoft", data={"csrf": auth.csrf_token(user.id)})
    monkeypatch.setattr(mcp_client, "_post_form",
                        lambda *_a: {"error": "authorization_pending"})
    assert client.get("/connect/microsoft/poll").json() == {"done": False}


def test_a_failed_microsoft_connect_does_not_leak_the_exception(app, client, monkeypatch, caplog):
    user = sign_in(app, client)
    from timesheet.collectors import mcp_client
    from timesheet.service import auth, mcp_connect
    def boom(store, uid):
        raise mcp_client.McpError("secret-internal-detail")
    monkeypatch.setattr(mcp_connect, "start", boom)
    r = client.post("/connect/microsoft", data={"csrf": auth.csrf_token(user.id)},
                    follow_redirects=False)
    assert r.status_code == 303
    assert quote(app.MCP_FAILED, safe="") in r.headers["location"]
    assert "secret-internal-detail" not in r.headers["location"]
    assert "secret-internal-detail" in caplog.text  # the real reason reaches the server log


def test_a_failed_microsoft_poll_does_not_leak_the_exception(app, client, monkeypatch, caplog):
    sign_in(app, client)
    from timesheet.collectors import mcp_client
    from timesheet.service import mcp_connect
    def boom(store, uid):
        raise mcp_client.McpAuthError("secret-internal-detail")
    monkeypatch.setattr(mcp_connect, "finish", boom)
    r = client.get("/connect/microsoft/poll")
    assert r.status_code == 200
    assert r.json() == {"done": False, "error": app.MCP_AUTH_FAILED}
    assert "secret-internal-detail" not in r.text
    assert "secret-internal-detail" in caplog.text


def test_a_failed_microsoft_finish_does_not_leak_the_exception(app, client, monkeypatch, caplog):
    user = sign_in(app, client)
    from timesheet.collectors import mcp_client
    from timesheet.service import auth, mcp_connect

    def boom(store, uid):
        raise mcp_client.McpError("secret-internal-detail")

    monkeypatch.setattr(mcp_connect, "finish", boom)
    r = client.post("/connect/microsoft/finish", data={"csrf": auth.csrf_token(user.id)},
                    follow_redirects=False)
    assert r.status_code == 303
    assert quote(app.MCP_FAILED, safe="") in r.headers["location"]
    assert "secret-internal-detail" not in r.headers["location"]
    assert "secret-internal-detail" in caplog.text


def test_a_completed_sign_in_stores_the_token_encrypted(app, client, monkeypatch):
    user = sign_in(app, client)
    from timesheet.collectors import mcp_client
    from timesheet.collectors.mcp_client import McpSession
    from timesheet.service.store import MICROSOFT
    monkeypatch.setattr(mcp_client, "_post_form", lambda *_a: {
        "user_code": "A", "verification_uri": "https://x.invalid",
        "device_code": "d", "expires_in": 900, "interval": 5})
    from timesheet.service import auth
    client.post("/connect/microsoft", data={"csrf": auth.csrf_token(user.id)})

    monkeypatch.setattr(mcp_client, "_post_form", lambda *_a: {
        "access_token": "at", "refresh_token": "the-refresh-token"})
    monkeypatch.setattr(McpSession, "me", lambda _s: {"userPrincipalName": "alice@x.invalid"})
    assert client.get("/connect/microsoft/poll").json() == {"done": True}

    assert app._store.get_credential(ALICE, MICROSOFT)["refresh_token"] == "the-refresh-token"
    assert app._store.credential_meta(ALICE, MICROSOFT)["account"] == "alice@x.invalid"
    assert "Connected as alice@x.invalid" in client.get("/connections").text


def test_disconnecting_removes_the_token(app, client):
    user = sign_in(app, client)
    from timesheet.service import auth
    from timesheet.service.store import MICROSOFT
    app._store.put_credential(ALICE, MICROSOFT, {"refresh_token": "r"}, account="a@x.invalid")
    client.post("/connect/microsoft/disconnect", data={"csrf": auth.csrf_token(user.id)},
                follow_redirects=False)
    assert app._store.credential_meta(ALICE, MICROSOFT) is None


# --- ingest ----------------------------------------------------------------


def _ingest_payload():
    return {"week_start": "2026-07-20", "meetings": FIXTURE["meetings"]}


def test_ingest_needs_the_right_account_and_token(app, client, monkeypatch):
    sign_in(app, client)
    client.cookies.clear()
    from timesheet.service import security
    monkeypatch.setattr(app, "build_from_ingest",
                        lambda payload, cfg, sources=None, llm=None:
                        (date(2026, 7, 20), app._fixture_days(cfg)))

    assert client.post("/api/ingest", json=_ingest_payload()).status_code == 401
    assert client.post("/api/ingest", json=_ingest_payload(),
                       headers={"X-Account": ALICE, "X-Ingest-Token": "wrong"}
                       ).status_code == 401
    ok = client.post("/api/ingest", json=_ingest_payload(), headers={
        "X-Account": ALICE, "X-Ingest-Token": security.ingest_token(ALICE)})
    assert ok.status_code == 200 and ok.json()["ok"] is True


def test_one_accounts_ingest_token_does_not_open_another(app, client):
    """A deployment-wide secret would let any leaked automation write into
    everybody's timesheet."""
    sign_in(app, client)
    sign_in(app, client, uid=BOB, login="bob")
    client.cookies.clear()
    from timesheet.service import security
    r = client.post("/api/ingest", json=_ingest_payload(), headers={
        "X-Account": BOB, "X-Ingest-Token": security.ingest_token(ALICE)})
    assert r.status_code == 401


# --- delivery --------------------------------------------------------------


def test_send_now_reports_what_actually_happened(app, client, monkeypatch):
    user = sign_in(app, client, delivery_channel="email", delivery_enabled=True,
                   manager_email="boss@example.invalid")
    from timesheet.service import auth, delivery
    monkeypatch.setattr(delivery, "send", lambda *a, **k: delivery.Delivery(
        "email", False, target="boss@example.invalid", reason="the mail server said no"))
    r = client.post("/deliver", data={"csrf": auth.csrf_token(user.id)},
                    follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert "Sending+failed" in r.headers["location"].replace("%20", "+")
    assert "mail+server+said+no" not in r.headers["location"].replace("%20", "+")


def test_send_delivers_the_period_on_screen_not_always_this_week(app, client, monkeypatch):
    """What is displayed is what gets sent. The button used to post nothing at
    all, so looking at last month and pressing Send mailed this week."""
    user = sign_in(app, client, delivery_channel="email", delivery_enabled=True,
                   manager_email="boss@example.invalid")
    from timesheet.service import auth, delivery
    sent = {}

    def _capture(u, days, meta, **kw):
        sent.update(meta=meta, period=kw.get("period"), manual=kw.get("manual"))
        return delivery.Delivery("email", True, target="boss@example.invalid")

    monkeypatch.setattr(delivery, "send", _capture)
    r = client.post("/deliver", data={"csrf": auth.csrf_token(user.id),
                                      "from": "2026-07-20", "to": "2026-07-22",
                                      "back": "/"},
                    follow_redirects=False)
    assert sent["period"] == "from=2026-07-20&to=2026-07-22"
    assert sent["meta"]["week_start"] == "2026-07-20 to 2026-07-22"
    assert sent["manual"] is True
    # ...and it comes back to the same view, with the outcome on it.
    assert r.headers["location"].startswith("/?from=2026-07-20&to=2026-07-22&message=")


def test_the_send_button_only_shows_once_a_recipient_exists(app, client):
    sign_in(app, client)
    assert "/deliver" not in client.get("/").text
    sign_in(app, client, delivery_channel="email", manager_email="boss@example.invalid")
    assert "/deliver" in client.get("/").text


def test_a_manual_send_works_with_the_automatic_switch_off(app, client, monkeypatch):
    """The switch governs what leaves here unattended. A Send button that
    silently does nothing is its own kind of dishonest."""
    user = sign_in(app, client, delivery_channel="email", delivery_enabled=False,
                   manager_email="boss@example.invalid")
    from timesheet.service import auth, delivery
    monkeypatch.setattr(delivery, "send", lambda *a, **k: delivery.Delivery(
        "email", True, target="boss@example.invalid"))
    r = client.post("/deliver", data={"csrf": auth.csrf_token(user.id)},
                    follow_redirects=False)
    assert "message=" in r.headers["location"]


def test_a_send_cannot_be_redirected_off_the_service(app, client, monkeypatch):
    user = sign_in(app, client, delivery_channel="email", delivery_enabled=True,
                   manager_email="boss@example.invalid")
    from timesheet.service import auth, delivery
    monkeypatch.setattr(delivery, "send", lambda *a, **k: delivery.Delivery(
        "email", True, target="boss@example.invalid"))
    r = client.post("/deliver", data={"csrf": auth.csrf_token(user.id),
                                      "back": "https://evil.example/"},
                    follow_redirects=False)
    assert r.headers["location"].startswith("/connections?")


def _failed_send(app, client, monkeypatch, reason, caplog):
    from timesheet.service import auth, delivery
    user = sign_in(app, client, delivery_channel="email", delivery_enabled=True,
                   manager_email="boss@example.invalid")
    monkeypatch.setattr(delivery, "send", lambda *a, **k: delivery.Delivery(
        "email", False, target="boss@example.invalid", reason=reason))
    caplog.set_level("INFO")
    return client.post("/deliver", data={"csrf": auth.csrf_token(user.id)},
                       follow_redirects=False)


def test_a_failed_manual_send_does_not_put_the_connector_error_in_the_redirect(
        app, client, monkeypatch, caplog):
    r = _failed_send(app, client, monkeypatch, SECRET, caplog)
    assert "error=" in r.headers["location"]
    assert SECRET not in r.headers["location"]
    assert SECRET in caplog.text  # the real reason still reaches the server log
    assert "Traceback" not in caplog.text


def test_an_unknown_failed_send_gets_the_generic_message(app, client, monkeypatch, caplog):
    from urllib.parse import unquote
    r = _failed_send(app, client, monkeypatch, '{"error": {"code": "x"}}', caplog)
    assert unquote(r.headers["location"]).endswith(
        "Sending failed. Check the server logs for details.")
    assert "code" not in unquote(r.headers["location"])


def test_a_missing_teams_scope_gets_its_fixed_actionable_message(
        app, client, monkeypatch, caplog):
    from urllib.parse import unquote
    reason = "FORBIDDEN: Missing scope ChatMessage.Send on /v1/chats/42 {raw}"
    r = _failed_send(app, client, monkeypatch, reason, caplog)
    location = unquote(r.headers["location"].replace("+", " "))
    assert "lacks the ChatMessage.Send permission" in location
    assert "/v1/chats" not in location
    assert "{raw}" not in location
    assert reason in caplog.text


@pytest.mark.parametrize("reason,expected", [
    ("delivery is switched off for this account", "switched off for this account"),
    ("Teams delivery is switched off on this deployment \u2014 set TIMESHEET_CHAT=true only "
     "if your tenant grants the connector ChatMessage.Send", "off on this deployment"),
    ("FORBIDDEN: Missing scope ChatMessage.Send", "lacks the ChatMessage.Send"),
    ("Microsoft is not connected for this account", "Microsoft is not connected"),
    ("this deployment has no mail server configured", "no mail server configured"),
    ("no recipient configured for email", "No recipient is set"),
    ("held back, part of the week could not be read: Missing scope x; not connected",
     "part of the week could not be read"),
])
def test_each_known_failure_gets_its_own_fixed_sentence(
        app, client, monkeypatch, caplog, reason, expected):
    from urllib.parse import unquote
    r = _failed_send(app, client, monkeypatch, reason, caplog)
    assert expected in unquote(r.headers["location"].replace("+", " "))


def test_a_failed_send_message_is_shown_escaped_on_the_page(app, client):
    sign_in(app, client, delivery_channel="email", delivery_enabled=True,
            manager_email="boss@example.invalid")
    r = client.get("/?error=%3Cscript%3Ex%3C%2Fscript%3E")
    assert "<script>x</script>" not in r.text
    assert "&lt;script&gt;" in r.text


def test_a_successful_manual_send_still_reports_what_was_sent(app, client, monkeypatch):
    from urllib.parse import unquote

    from timesheet.service import auth, delivery
    user = sign_in(app, client, delivery_channel="email", delivery_enabled=True,
                   manager_email="boss@example.invalid")
    d = delivery.Delivery("email", True, target="boss@example.invalid")
    monkeypatch.setattr(delivery, "send", lambda *a, **k: d)
    r = client.post("/deliver", data={"csrf": auth.csrf_token(user.id)},
                    follow_redirects=False)
    assert "message=" in r.headers["location"]
    assert "boss@example.invalid" in unquote(r.headers["location"])


def test_a_test_send_goes_to_the_account_holder_and_nobody_else(app, client, monkeypatch):
    user = sign_in(app, client, delivery_channel="email", delivery_enabled=True,
                   manager_email="boss@example.invalid")
    user.email = "alice@example.invalid"
    app._store.save_user(user)
    from timesheet.service import auth, delivery
    seen = {}

    def _test_send(u, *, to="", **kw):
        seen["to"] = to or u.email
        return delivery.Delivery("email", True, target=seen["to"])

    monkeypatch.setattr(delivery, "send_test", _test_send)
    client.post("/deliver/test", data={"csrf": auth.csrf_token(user.id)},
                follow_redirects=False)
    assert seen["to"] == "alice@example.invalid"


def test_checking_the_mail_server_sends_nothing(app, client, monkeypatch):
    user = sign_in(app, client)
    from timesheet.service import auth, delivery
    monkeypatch.setattr(delivery, "check_email", lambda **k: "")
    monkeypatch.setattr(delivery, "send", lambda *a, **k: pytest.fail("a check must not send"))
    r = client.post("/deliver/check", data={"csrf": auth.csrf_token(user.id)},
                    follow_redirects=False)
    assert "message=" in r.headers["location"]


def test_teams_is_not_offered_as_a_channel_unless_the_deployment_allows_it(app, client):
    sign_in(app, client)
    page = client.get("/settings").text
    assert 'value="email"' in page
    assert 'value="chat"' not in page
    assert "switched off on this deployment" in page


# --- housekeeping ----------------------------------------------------------


def test_healthz_stays_database_free(client):
    """A database call here turns a slow database into a crash-loop, which is
    precisely when the pod needs to stay up."""
    assert client.get("/healthz").json() == {"ok": True}


def test_signing_out_clears_the_cookie(app, client):
    user = sign_in(app, client)
    from timesheet.service import auth
    r = client.post("/auth/logout", data={"csrf": auth.csrf_token(user.id)},
                    follow_redirects=False)
    assert "Max-Age=0" in r.headers["set-cookie"]


def test_deleting_an_account_needs_the_word(app, client):
    user = sign_in(app, client)
    from timesheet.service import auth
    client.post("/account/delete", data={"csrf": auth.csrf_token(user.id), "confirm": "yes"},
                follow_redirects=False)
    assert app._store.get_user(ALICE) is not None
    client.post("/account/delete", data={"csrf": auth.csrf_token(user.id), "confirm": "DELETE"},
                follow_redirects=False)
    assert app._store.get_user(ALICE) is None


def test_a_settings_save_error_does_not_show_the_internal_error(app, client, monkeypatch, caplog):
    from timesheet.service import auth, users
    user = sign_in(app, client)
    def boom(name, value):
        raise ValueError(SECRET)
    monkeypatch.setattr(users, "coerce", boom)
    r = client.post("/settings", data={"csrf": auth.csrf_token(user.id), "day_start": "09:00"},
                    follow_redirects=False)
    assert r.status_code == 400
    assert "could not be saved" in r.text
    assert SECRET not in r.text
    assert "Traceback" not in r.text
    assert SECRET in caplog.text  # the real reason still reaches the server log
