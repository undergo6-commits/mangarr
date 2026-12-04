"""Fork: Settings → MangaDex Account → Test login."""

import pytest
import respx
from httpx import Response

from mangarr.sources import mangadex


@respx.mock
async def test_successful_login_reports_the_account():
    auth = respx.post(mangadex.AUTH_URL).mock(return_value=Response(200, json={"access_token": "t"}))
    respx.get(f"{mangadex.API_URL}/user/me").mock(return_value=Response(200, json={
        "data": {"attributes": {"username": "reader42"}},
    }))
    assert await mangadex.test_login("id", "secret", "reader42", "pw") == "reader42"
    assert b"grant_type=password" in auth.calls[0].request.content


@respx.mock
@pytest.mark.parametrize("description,hint", [
    ("Invalid client or Invalid client credentials", "client ID and secret"),
    ("Invalid user credentials", "username and password"),
])
async def test_rejected_login_says_which_part_is_wrong(description, hint):
    respx.post(mangadex.AUTH_URL).mock(return_value=Response(
        401, json={"error": "invalid_client", "error_description": description},
    ))
    with pytest.raises(mangadex.MangaDexLoginError, match=hint):
        await mangadex.test_login("id", "secret", "u", "p")


async def test_missing_fields_are_reported_without_calling_mangadex():
    with pytest.raises(mangadex.MangaDexLoginError, match="all four fields"):
        await mangadex.test_login("id", "", "u", "p")
