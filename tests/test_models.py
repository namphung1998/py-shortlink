import json
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from shortlink.models import CreateLinkRequest, LinkResponse


@pytest.mark.parametrize("alias", ["abcdef", "abc-DE_", "1234567"])
def test_alias_accepted(alias):
    assert CreateLinkRequest(url="https://example.com", alias=alias).alias == alias


@pytest.mark.parametrize(
    "alias",
    ["abcde", "abcdefgh", "abc def", "abcdé1", "abcdef\n", "HEALTH", "metrics"],
)
def test_alias_rejected(alias):
    with pytest.raises(ValidationError):
        CreateLinkRequest(url="https://example.com", alias=alias)


def test_url_validation_edges():
    ok = ["https://example.com", "http://example.com/" + "a" * (2048 - 19)]
    bad = [
        "javascript:alert(1)",
        "ftp://x.com",
        "http://",
        "example.com",
        "http://example.com/" + "a" * (2049 - 19),
        " https://example.com",
        "https://example.com ",
        "http://:80",
        "https://@",
        "http://exa\nmple.com",
        "http://example.com/a b",
        "http://example.com/\t",
        "http://example.com/\x00",
        "http://example.com/\x7f",
    ]

    for url in ok:
        assert CreateLinkRequest(url=url).url == url
    for url in bad:
        with pytest.raises(ValidationError):
            CreateLinkRequest(url=url)


def test_url_stored_verbatim():
    url = "https://Example.com/a?b=1#c"

    assert CreateLinkRequest(url=url).url == url


def test_naive_expires_at_rejected():
    with pytest.raises(ValidationError):
        CreateLinkRequest(url="https://example.com", expires_at="2030-01-01T00:00:00")


def test_past_expires_at_rejected():
    with pytest.raises(ValidationError):
        CreateLinkRequest(url="https://example.com", expires_at="2000-01-01T00:00:00Z")


def test_expires_at_converted_to_utc():
    request = CreateLinkRequest(url="https://example.com", expires_at="2030-01-01T05:00:00+05:00")

    assert request.expires_at == datetime(2030, 1, 1, tzinfo=UTC)
    assert request.expires_at.tzinfo is not None
    assert request.expires_at.utcoffset() == timedelta(0)


def test_link_response_serializes_expires_at_as_utc_z():
    response = LinkResponse(
        code="abcdefg",
        short_url="http://localhost:8080/abcdefg",
        url="https://example.com",
        expires_at=datetime(2030, 1, 1, 5, 0, 0, tzinfo=timezone(timedelta(hours=5))),
    )

    assert response.model_dump(mode="json")["expires_at"] == "2030-01-01T00:00:00Z"
    assert json.loads(response.model_dump_json())["expires_at"] == "2030-01-01T00:00:00Z"


def test_link_response_expires_at_null_when_none():
    response = LinkResponse(
        code="abcdefg",
        short_url="http://localhost:8080/abcdefg",
        url="https://example.com",
        expires_at=None,
    )

    assert response.model_dump(mode="json")["expires_at"] is None
