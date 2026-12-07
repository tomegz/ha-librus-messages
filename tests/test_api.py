"""Exercise real HTTP request logic against mocked responses."""

import base64
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
from aioresponses import aioresponses

from custom_components.librus_messages.api import (
    AUTH,
    MESSAGES,
    SYNERGIA,
    ApiError,
    AuthError,
    LibrusClient,
    RateLimited,
    parse_body,
    parse_message,
    validate_url,
)


@pytest.fixture(autouse=True)
def aiohttp_mock_compatibility():
    """aioresponses 0.7.9 predates aiohttp 3.14's required stream_writer arg."""

    class MockResponse(aiohttp.ClientResponse):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("stream_writer", Mock(output_size=0))
            super().__init__(*args, **kwargs)

    with patch("aioresponses.core.ClientResponse", MockResponse):
        yield


def row(number=1, **overrides):
    return {
        "messageId": str(number),
        "senderName": "Example teacher",
        "topic": "Example subject",
        "content": base64.b64encode("Zażółć\nPrzykład".encode()).decode(),
        "sendDate": "2026-01-01T12:00:00",
        "readDate": None,
        **overrides,
    }


def detail(xml="<Message><Content><![CDATA[Pełna treść\nDrugi wiersz]]></Content></Message>"):
    return {"messageId": "1", "Message": base64.b64encode(xml.encode()).decode()}


def test_decode_full_body_without_interpreting_html():
    assert parse_body(detail(), "1") == "Pełna treść\nDrugi wiersz"
    assert parse_body(detail("<Message><Content/></Message>"), "1") == ""
    markup = '<img src="https://example.invalid/track">'
    assert (
        parse_body(detail(f"<Message><Content><![CDATA[{markup}]]></Content></Message>"), "1")
        == markup
    )


@pytest.mark.parametrize(
    "text",
    [
        "Drodzy Rodzice,\n\nPrzykładowa informacja.\nZażółć gęślą jaźń!",
        "  Pierwszy wiersz\r\nDrugi wiersz\rTrzeci wiersz\n",
        "Tekst z <b>dosłownym znacznikiem</b> i **Markdown**.",
        "",
    ],
)
def test_decode_plain_text_body(text):
    assert parse_body(detail(text), "1") == text


def test_decode_xml_body_with_utf8_bom():
    assert (
        parse_body(detail("\ufeff<Message><Content>Przykład</Content></Message>"), "1")
        == "Przykład"
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"messageId": "2", "Message": ""},
        {"messageId": "1", "Message": "not base64"},
        {"messageId": "1", "Message": base64.b64encode(b"\xff").decode()},
        detail("<Unexpected>text</Unexpected>"),
        detail("<Message><Actions/></Message>"),
        detail("<Message><Content>unterminated"),
        detail(
            '<!DOCTYPE Message [<!ENTITY x "secret">]><Message><Content>&x;</Content></Message>'
        ),
    ],
)
def test_bad_body_is_rejected_with_safe_error(payload):
    with pytest.raises(ApiError, match="^invalid_message_body$"):
        parse_body(payload, "1")


def mock_login(mock):
    mock.get(AUTH, status=401)
    mock.get(SYNERGIA + "/loguj/portalRodzina", status=302, headers={"Location": AUTH + "/form"})
    mock.get(AUTH + "/form", body="form")
    mock.post(AUTH + "/OAuth/Authorization?client_id=46", payload={"status": "ok"})
    mock.get(
        AUTH + "/OAuth/Authorization/2FA?client_id=46",
        status=302,
        headers={"Location": SYNERGIA + "/logged"},
    )
    mock.get(SYNERGIA + "/logged", body="logged in")
    mock_handoff(mock)


def mock_handoff(mock):
    target = MESSAGES + "/pobierz99/MultiDomainLogon/token/synthetic"
    mock.get(SYNERGIA + "/wiadomosci3", status=302, headers={"Location": target})
    mock.get(target, status=302, headers={"Location": "/unused"})
    mock.get(MESSAGES + "/api/me", payload={"syntheticIdentity": True})


def mock_inbox(mock, rows=None, unread=1):
    rows = [row()] if rows is None else rows
    mock.get(
        MESSAGES + "/api/inbox/messages?page=1&limit=10", payload={"data": rows, "total": len(rows)}
    )
    mock.get(MESSAGES + "/api/inbox/unreadMessagesCount", payload={"data": {"inbox": unread}})


def test_decode_preview_and_timezone():
    item = parse_message(row())
    assert item.preview == "Zażółć\nPrzykład"
    assert item.sent_at == datetime(2026, 1, 1, 11, tzinfo=UTC)
    assert not item.read
    assert "Example teacher" not in repr(item)
    assert parse_message(row(sendDate="2026-07-01T12:00:00")).sent_at.hour == 10


@pytest.mark.parametrize("character", ["ą", "€", "📩"])
def test_preview_truncated_inside_utf8_character(character):
    encoded_character = character.encode("utf-8")
    for kept_bytes in range(1, len(encoded_character)):
        prefix = "a" * (100 - kept_bytes)
        preview_bytes = prefix.encode() + encoded_character[:kept_bytes]
        preview = base64.b64encode(preview_bytes).decode()
        assert parse_message(row(content=preview)).preview == prefix
    complete = "Przykład " + character
    assert (
        parse_message(row(content=base64.b64encode(complete.encode()).decode())).preview == complete
    )


@pytest.mark.parametrize("preview_bytes", [b"abc\xff", b"abc\xc4x", b"abc\x80", b"abc\xed\xa0\x80"])
def test_preview_invalid_utf8_is_still_rejected(preview_bytes):
    with pytest.raises(ApiError, match="^invalid_message_metadata$"):
        parse_message(row(content=base64.b64encode(preview_bytes).decode()))


def test_preview_invalid_base64_is_still_rejected():
    with pytest.raises(ApiError, match="^invalid_message_metadata$"):
        parse_message(row(content="not base64"))


async def test_paginated_inbox_with_truncated_preview_still_syncs():
    preview = base64.b64encode(b"a" * 99 + "ą".encode()[:1]).decode()
    async with aiohttp.ClientSession() as session:
        api = LibrusClient(session, "example-login", "example-password")
        api._authenticated = True
        with aioresponses() as mock:
            mock.get(
                MESSAGES + "/api/inbox/messages?page=1&limit=10",
                payload={"data": [row(i) for i in range(1, 11)], "total": 11},
            )
            mock.get(
                MESSAGES + "/api/inbox/messages?page=2&limit=10",
                payload={"data": [row(11, content=preview)], "total": 11},
            )
            mock.get(MESSAGES + "/api/inbox/unreadMessagesCount", payload={"data": {"inbox": 2}})
            inbox = await api.fetch_inbox()
            assert len(inbox.messages) == 11
            assert inbox.latest.message_id == "11"
            assert inbox.latest.preview == "a" * 99
            assert inbox.unread == 2
            assert not any("/messages/" in str(url) for _, url in mock.requests)


@pytest.mark.parametrize(
    "url",
    [
        "http://api.librus.pl",
        "https://api.librus.pl.evil.example",
        "https://user@api.librus.pl",
        "https://api.librus.pl:444",
    ],
)
def test_destination_guard(url):
    with pytest.raises(ApiError, match="unexpected_destination"):
        validate_url(url)


async def test_fresh_login_metadata_only_and_session_reuse():
    async with aiohttp.ClientSession() as session:
        api = LibrusClient(session, "example-login", "example-password")
        with aioresponses() as mock:
            mock_login(mock)
            mock_inbox(mock)
            mock_inbox(mock)
            first = await api.fetch_inbox()
            second = await api.fetch_inbox()
            assert first == second
            assert first.unread == 1
            assert len(first.messages) == 1
            assert (
                sum(len(calls) for (method, _), calls in mock.requests.items() if method == "POST")
                == 1
            )
            assert not any("/messages/" in str(url) for _, url in mock.requests)


async def test_messages_cookie_recovery_does_not_repeat_password_login():
    async with aiohttp.ClientSession() as session:
        api = LibrusClient(session, "example-login", "example-password")
        api._authenticated = True
        with aioresponses() as mock:
            mock.get(MESSAGES + "/api/inbox/messages?page=1&limit=10", status=401)
            mock_handoff(mock)
            mock_inbox(mock)
            assert (await api.fetch_inbox()).unread == 1
            assert all(method == "GET" for method, _ in mock.requests)


@pytest.mark.parametrize("handoff_status", [200, 302, 401])
async def test_complete_session_loss_repeats_login_once(handoff_status):
    async with aiohttp.ClientSession() as session:
        api = LibrusClient(session, "example-login", "example-password")
        api._authenticated = True
        with aioresponses() as mock:
            mock.get(MESSAGES + "/api/inbox/messages?page=1&limit=10", status=401)
            mock.get(
                SYNERGIA + "/wiadomosci3",
                status=handoff_status,
                headers={"Location": AUTH + "/form"} if handoff_status == 302 else {},
                body="<html>Sign in</html>" if handoff_status == 200 else "",
            )
            mock_login(mock)
            mock_inbox(mock)
            assert (await api.fetch_inbox()).unread == 1
            assert (
                sum(len(calls) for (method, _), calls in mock.requests.items() if method == "POST")
                == 1
            )


async def test_pagination_includes_all_rows():
    async with aiohttp.ClientSession() as session:
        api = LibrusClient(session, "example-login", "example-password")
        api._authenticated = True
        with aioresponses() as mock:
            mock.get(
                MESSAGES + "/api/inbox/messages?page=1&limit=10",
                payload={"data": [row(i) for i in range(1, 11)], "total": 11},
            )
            mock.get(
                MESSAGES + "/api/inbox/messages?page=2&limit=10",
                payload={"data": [row(11)], "total": 11},
            )
            mock.get(MESSAGES + "/api/inbox/unreadMessagesCount", payload={"data": {"inbox": 4}})
            result = await api.fetch_inbox()
            assert len(result.messages) == 11
            assert result.unread == 4


@pytest.mark.parametrize(
    "second",
    [{"data": [row(1)], "total": 2}, {"data": [], "total": 2}, {"data": [row(2)], "total": 3}],
)
async def test_inconsistent_pagination_fails(second):
    async with aiohttp.ClientSession() as session:
        api = LibrusClient(session, "example-login", "example-password")
        api._authenticated = True
        with aioresponses() as mock:
            mock.get(
                MESSAGES + "/api/inbox/messages?page=1&limit=10",
                payload={"data": [row(1)], "total": 2},
            )
            mock.get(MESSAGES + "/api/inbox/messages?page=2&limit=10", payload=second)
            with pytest.raises(ApiError):
                await api.fetch_inbox()


async def test_full_content_endpoint_is_forbidden():
    async with aiohttp.ClientSession() as session:
        api = LibrusClient(session, "example-login", "example-password")
        with patch.object(api, "_request", new_callable=AsyncMock) as request:
            with pytest.raises(ApiError, match="unsupported_endpoint"):
                await api._api("/inbox/messages/123")
            request.assert_not_called()


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize(
    "encoded_body",
    [
        "<Message><Content><![CDATA[Pełna treść\nDrugi wiersz]]></Content></Message>",
        "Pełna treść\nDrugi wiersz",
    ],
)
async def test_explicit_read_fetches_only_requested_body_and_recovers_session(
    expired, encoded_body
):
    async with aiohttp.ClientSession() as session:
        api = LibrusClient(session, "example-login", "example-password")
        api._authenticated = True
        with aioresponses() as mock:
            url = MESSAGES + "/api/inbox/messages/1"
            if expired:
                mock.get(url, status=401)
                mock_handoff(mock)
            mock.get(url, payload={"data": detail(encoded_body)})
            assert await api.read_message("1") == "Pełna treść\nDrugi wiersz"
            details = [
                (str(url), calls)
                for (_, url), calls in mock.requests.items()
                if "/messages/" in str(url)
            ]
            assert len(details) == 1
            assert details[0][0] == url
            assert len(details[0][1]) == (2 if expired else 1)


@pytest.mark.parametrize("message_id", ["", "../me", "1?x=2", "1/2", 1])
async def test_bad_read_id_never_reaches_network(message_id):
    async with aiohttp.ClientSession() as session:
        api = LibrusClient(session, "example-login", "example-password")
        with patch.object(api, "_request", new_callable=AsyncMock) as request:
            with pytest.raises(ApiError, match="invalid_message_id"):
                await api.read_message(message_id)
            request.assert_not_called()


async def test_read_connection_failure_is_not_retried_or_exposed():
    async with aiohttp.ClientSession() as session:
        api = LibrusClient(session, "example-login", "example-password")
        api._authenticated = True
        with aioresponses() as mock:
            mock.get(
                MESSAGES + "/api/inbox/messages/1",
                exception=aiohttp.ClientConnectionError("private body"),
            )
            with pytest.raises(ApiError, match="^connection_failed$"):
                await api.read_message("1")
            assert sum(len(calls) for calls in mock.requests.values()) == 1


async def test_connection_errors_are_redacted():
    async with aiohttp.ClientSession() as session:
        api = LibrusClient(session, "example-login", "example-password")
        with aioresponses() as mock:
            mock.get(AUTH, exception=aiohttp.ClientConnectionError("synthetic-sensitive-token"))
            with pytest.raises(ApiError, match="^connection_failed$"):
                await api.fetch_inbox()


@pytest.mark.parametrize("status,expected", [(403, ApiError), (429, RateLimited)])
async def test_service_errors_do_not_become_bad_password(status, expected):
    async with aiohttp.ClientSession() as session:
        api = LibrusClient(session, "example-login", "example-password")
        with aioresponses() as mock:
            mock.get(AUTH, status=status)
            with pytest.raises(expected) as caught:
                await api.fetch_inbox()
            assert not isinstance(caught.value, AuthError)
