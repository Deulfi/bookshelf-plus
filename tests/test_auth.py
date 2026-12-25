from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from bookshelf import __main__ as command_line
from bookshelf.config import Settings
from bookshelf.db import utcnow
from bookshelf.deps import SESSION_COOKIE
from bookshelf.models import AuthSession, User

from .conftest import ADMIN


def test_fresh_install_redirects_to_setup(client: TestClient) -> None:
    response = client.get("/", follow_redirects=True)
    assert response.url.path == "/setup"


def test_setup_only_works_once(admin_client: TestClient) -> None:
    response = admin_client.get("/setup", follow_redirects=False)
    assert response.headers["location"] == "/login"


def test_a_second_setup_creates_no_administrator(admin_client: TestClient) -> None:
    stranger = {"username": "eve", "password": "evepass1", "password_confirm": "evepass1"}
    admin_client.cookies.clear()
    admin_client.post("/setup", data=stranger)
    with admin_client.app.state.sessionmaker() as db:
        assert db.scalars(select(User.username)).all() == [ADMIN[0]]


def test_signing_out_ends_only_that_login(admin_client: TestClient) -> None:
    phone = admin_client.cookies[SESSION_COOKIE]
    admin_client.cookies.clear()
    admin_client.post("/login", data={"username": ADMIN[0], "password": ADMIN[1]})
    laptop = admin_client.cookies[SESSION_COOKIE]
    admin_client.post("/logout")
    for token, status in ((laptop, 303), (phone, 200)):
        admin_client.cookies.set(SESSION_COOKIE, token)
        assert admin_client.get("/", follow_redirects=False).status_code == status


def test_a_new_password_signs_out_the_other_devices(admin_client: TestClient) -> None:
    phone = admin_client.cookies[SESSION_COOKIE]
    admin_client.cookies.clear()
    admin_client.post("/login", data={"username": ADMIN[0], "password": ADMIN[1]})
    new = {"new_password": "newpass12", "new_password_confirm": "newpass12"}
    admin_client.post("/settings/password", data={"current_password": ADMIN[1], **new})
    assert admin_client.get("/", follow_redirects=False).status_code == 200
    admin_client.cookies.clear()
    admin_client.cookies.set(SESSION_COOKIE, phone)
    assert admin_client.get("/", follow_redirects=False).status_code == 303


def test_an_expired_login_is_refused(admin_client: TestClient) -> None:
    with admin_client.app.state.sessionmaker() as db:
        db.execute(update(AuthSession).values(expires_at=utcnow() - timedelta(minutes=1)))
        db.commit()
    assert admin_client.get("/", follow_redirects=False).status_code == 303


def test_login_logout(admin_client: TestClient) -> None:
    admin_client.post("/logout")
    assert admin_client.get("/", follow_redirects=False).status_code == 303

    bad = admin_client.post("/login", data={"username": "admin", "password": "nope"})
    assert bad.status_code == 401
    assert "Wrong username or password" in bad.text

    good = admin_client.post(
        "/login", data={"username": "ADMIN", "password": ADMIN[1]}, follow_redirects=False
    )
    assert good.status_code == 303
    assert admin_client.get("/").status_code == 200


def test_open_redirect_is_blocked(admin_client: TestClient) -> None:
    admin_client.post("/logout")
    response = admin_client.post(
        "/login",
        data={"username": ADMIN[0], "password": ADMIN[1], "next": "//evil.example"},
        follow_redirects=False,
    )
    assert response.headers["location"] == "/"


def test_admin_manages_users(admin_client: TestClient) -> None:
    created = admin_client.post("/admin/users", data={"username": "Bob", "password": "bobpass1"})
    assert created.status_code == 200
    assert "bob" in created.text

    duplicate = admin_client.post("/admin/users", data={"username": "bob", "password": "x" * 8})
    assert duplicate.status_code == 422

    short = admin_client.post("/admin/users", data={"username": "carol", "password": "123"})
    assert short.status_code == 422


def test_non_admin_cannot_manage_users(admin_client: TestClient, client: TestClient) -> None:
    admin_client.post("/admin/users", data={"username": "bob", "password": "bobpass1"})
    admin_client.post("/logout")
    client.post("/login", data={"username": "bob", "password": "bobpass1"})
    assert client.get("/admin/users").status_code == 403


def test_change_password(admin_client: TestClient) -> None:
    wrong = admin_client.post(
        "/settings/password",
        data={
            "current_password": "x",
            "new_password": "newpass1",
            "new_password_confirm": "newpass1",
        },
    )
    assert wrong.status_code == 422

    ok = admin_client.post(
        "/settings/password",
        data={
            "current_password": ADMIN[1],
            "new_password": "newpass1",
            "new_password_confirm": "newpass1",
        },
    )
    assert ok.status_code == 200
    admin_client.post("/logout")
    response = admin_client.post(
        "/login", data={"username": "admin", "password": "newpass1"}, follow_redirects=False
    )
    assert response.status_code == 303


@pytest.mark.parametrize("way", ["page", "command"])
def test_a_password_reset_ends_the_old_logins(
    admin_client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    other = TestClient(admin_client.app, follow_redirects=False)
    other.post("/login", data={"username": ADMIN[0], "password": ADMIN[1]})
    assert other.get("/").status_code == 200
    if way == "page":  # administrators can reset their own password there too
        admin_client.post("/admin/users/1/password", data={"password": "newpass1"})
        assert admin_client.get("/", follow_redirects=False).status_code == 200
    else:
        monkeypatch.setenv("BOOKSHELF_DATA_DIR", str(settings.data_dir))
        command_line.main(["set-password", ADMIN[0], "--password", "newpass1"])
    assert other.get("/").status_code == 303


def test_signing_in_again_returns_to_the_page_not_to_a_fragment(admin_client: TestClient) -> None:
    admin_client.post("/logout")
    page = {"HX-Request": "true", "HX-Current-URL": "http://testserver/books/1?sessions_page=2"}
    for response in (
        admin_client.get("/books/1/sessions?page=2", headers=page),
        admin_client.post("/books/1/progress/delete", headers=page),
    ):
        assert response.headers["HX-Redirect"] == "/login?next=/books/1%3Fsessions_page%3D2"
    for headers in (
        {"HX-Request": "true"},
        {"HX-Request": "true", "HX-Current-URL": "http://testserver/"},
    ):
        response = admin_client.get("/books/1/sessions", headers=headers)
        assert response.headers["HX-Redirect"] == "/login"
