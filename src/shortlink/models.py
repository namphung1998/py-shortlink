import re
from datetime import UTC, datetime
from urllib.parse import urlsplit

from pydantic import AwareDatetime, BaseModel, field_serializer, field_validator

ALIAS_PATTERN = r"[A-Za-z0-9_-]{6,7}"
RESERVED_ALIASES = frozenset({"health", "metrics"})
MAX_URL_LENGTH = 2048
CONTROL_OR_WHITESPACE = re.compile(r"[\x00-\x20\x7f]")


class CreateLinkRequest(BaseModel):
    url: str
    alias: str | None = None
    expires_at: AwareDatetime | None = None

    @field_validator("url")
    @classmethod
    def check_url(cls, url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("url must be an absolute http or https URL with a host")
        if len(url) > MAX_URL_LENGTH:
            raise ValueError(f"url must be at most {MAX_URL_LENGTH} characters")
        if CONTROL_OR_WHITESPACE.search(url):
            raise ValueError("url must not contain whitespace or control characters")
        return url

    @field_validator("alias")
    @classmethod
    def check_alias(cls, alias: str | None) -> str | None:
        if alias is None:
            return alias
        if not re.fullmatch(ALIAS_PATTERN, alias):
            raise ValueError("alias must be 6 or 7 characters: A-Z, a-z, 0-9, '_' or '-'")
        if alias.lower() in RESERVED_ALIASES:
            raise ValueError("alias is reserved")
        return alias

    @field_validator("expires_at")
    @classmethod
    def check_expires_at(cls, expires_at: datetime | None) -> datetime | None:
        if expires_at is None:
            return expires_at
        utc_expires_at = expires_at.astimezone(UTC)
        if utc_expires_at <= datetime.now(UTC):
            raise ValueError("expires_at must be in the future")
        return utc_expires_at


class LinkResponse(BaseModel):
    code: str
    short_url: str
    url: str
    expires_at: datetime | None

    @field_serializer("expires_at", when_used="json")
    def serialize_expires_at(self, expires_at: datetime | None) -> str | None:
        if expires_at is None:
            return None
        return expires_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
