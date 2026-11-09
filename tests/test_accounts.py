from collections.abc import Callable

from fastapi.testclient import TestClient

from tests.conftest import PlayerHandle, new_game, new_player

PHONE = "+14155550123"


def sign_in(client: TestClient, phone: str = PHONE, headers: dict[str, str] | None = None) -> dict:
    started = client.post("/auth/phone/start", json={"phone": phone})
    assert started.status_code == 202, started.text
    code = started.json()["dev_code"]
    verified = client.post(
        "/auth/phone/verify", json={"phone": phone, "code": code}, headers=headers or {}
    )
    assert verified.status_code == 200, verified.text
    body: dict = verified.json()
    return body


def handle(body: dict) -> PlayerHandle:
    return PlayerHandle(id=body["player"]["id"], token=body["token"])


def test_new_phone_creates_an_account(client: TestClient) -> None:
    body = sign_in(client)
    assert body["is_new"] is True
    assert body["player"]["phone"] == PHONE
    assert body["player"]["username"] is None
    me = client.get("/players/me", headers=handle(body).headers).json()
    assert me["phone"] == PHONE


def test_same_phone_signs_back_in(client: TestClient) -> None:
    first = sign_in(client)
    client.app.state.send_limiter.settings.phone_resend_after_s = 0  # skip the resend gap
    second = sign_in(client)
    assert second["is_new"] is False
    assert second["player"]["id"] == first["player"]["id"]


def test_wrong_code_is_rejected_and_attempts_run_out(
    make_client: Callable[..., TestClient],
) -> None:
    client = make_client(phone_code_max_attempts=2)
    client.post("/auth/phone/start", json={"phone": PHONE})
    wrong = {"phone": PHONE, "code": "000000"}
    code = client.app.state.phone_verifier.pending[PHONE].code
    if code == "000000":
        wrong["code"] = "111111"
    first = client.post("/auth/phone/verify", json=wrong)
    assert first.status_code == 400
    assert "isn't right" in first.json()["detail"]
    client.post("/auth/phone/verify", json=wrong)
    # Out of attempts: even the right code no longer works.
    locked = client.post("/auth/phone/verify", json={"phone": PHONE, "code": code})
    assert locked.status_code == 400
    assert "new one" in locked.json()["detail"]


def test_bad_phone_numbers_are_rejected(client: TestClient) -> None:
    for phone in ["4155550123", "+0123456789", "+1 415 555 0123", "+1415abc0123"]:
        assert client.post("/auth/phone/start", json={"phone": phone}).status_code == 422


def test_codes_are_rate_limited(make_client: Callable[..., TestClient]) -> None:
    client = make_client(phone_resend_after_s=30)
    assert client.post("/auth/phone/start", json={"phone": PHONE}).status_code == 202
    again = client.post("/auth/phone/start", json={"phone": PHONE})
    assert again.status_code == 429
    assert int(again.headers["Retry-After"]) > 0

    hourly = make_client(phone_resend_after_s=0, phone_codes_per_hour=2)
    for _ in range(2):
        assert hourly.post("/auth/phone/start", json={"phone": PHONE}).status_code == 202
    assert hourly.post("/auth/phone/start", json={"phone": PHONE}).status_code == 429


def test_guest_keeps_their_player_when_adding_a_phone(client: TestClient) -> None:
    guest = new_player(client, "Ada")
    new_game(client, guest)
    body = sign_in(client, headers=guest.headers)
    assert body["is_new"] is True
    assert body["player"]["id"] == guest.id
    assert body["player"]["display_name"] == "Ada"


def test_username_rules_and_availability(client: TestClient) -> None:
    me = handle(sign_in(client))
    check = lambda name: client.get(f"/players/usernames/{name}", headers=me.headers).json()  # noqa: E731
    assert check("Yash_P")["available"] is True
    assert check("Yash_P")["username"] == "yash_p"
    for bad in ["ab", "has space", ".dot", "a..b", "12345", "admin", "x" * 21]:
        result = check(bad)
        assert result["available"] is False, bad
        assert result["reason"]

    updated = client.patch(
        "/players/me", json={"username": "@Yash_P", "display_name": " Yash "}, headers=me.headers
    )
    assert updated.status_code == 200, updated.text
    assert (updated.json()["username"], updated.json()["display_name"]) == ("yash_p", "Yash")
    # Your own username shows as available to you.
    assert check("yash_p")["available"] is True

    client.app.state.send_limiter.settings.phone_resend_after_s = 0
    other = handle(sign_in(client, "+14155550199"))
    assert client.get("/players/usernames/YASH_P", headers=other.headers).json() == {
        "username": "yash_p",
        "available": False,
        "reason": "That username is taken.",
    }
    taken = client.patch("/players/me", json={"username": "yash_p"}, headers=other.headers)
    assert taken.status_code == 409


def test_delete_account_wipes_data_and_tokens(client: TestClient) -> None:
    me = handle(sign_in(client))
    client.patch("/players/me", json={"username": "gone_soon"}, headers=me.headers)
    game = new_game(client, me)
    friend = new_player(client, "friend")
    client.post("/games/join", json={"join_code": game["join_code"]}, headers=friend.headers)

    assert client.delete("/players/me", headers=me.headers).status_code == 204
    assert client.get("/players/me", headers=me.headers).status_code == 401

    # Games the deleted player was in still load for everyone else, with the name wiped.
    seen = client.get(f"/games/{game['id']}", headers=friend.headers)
    assert seen.status_code == 200
    names = {gp["player"]["display_name"] for gp in seen.json()["players"]}
    assert names == {"Deleted player", "friend"}
    assert all(gp["player"]["username"] is None for gp in seen.json()["players"])

    # The phone and username are free again; signing in makes a brand-new account.
    client.app.state.send_limiter.settings.phone_resend_after_s = 0
    fresh = sign_in(client)
    assert fresh["is_new"] is True
    assert fresh["player"]["id"] != me.id
    available = client.get("/players/usernames/gone_soon", headers=handle(fresh).headers).json()
    assert available["available"] is True
