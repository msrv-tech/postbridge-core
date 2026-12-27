"""Owner-saved publication copy. Only text remains after validation."""

from typing import Annotated, Literal
from urllib.parse import urlsplit
import re
import unicodedata

from pydantic import BaseModel, ConfigDict, Field, field_validator

Locale = Literal["en", "ru"]
Title = Annotated[str, Field(min_length=1, max_length=60)]
Description = Annotated[str, Field(min_length=1, max_length=360)]
Signature = Annotated[str, Field(min_length=1, max_length=120)]
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}")


class PublicationCopy(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title_prefix_by_language: dict[Locale, Title] = Field(default_factory=dict)
    description_suffix_by_language: dict[Locale, Description] = Field(default_factory=dict)
    signature_by_language: dict[Locale, Signature] = Field(default_factory=dict)
    public_url: str | None = Field(default=None, min_length=8, max_length=240)

    @field_validator("title_prefix_by_language", "description_suffix_by_language", "signature_by_language")
    @classmethod
    def plain_text(cls, variants):
        if any(unicodedata.category(char).startswith("C") or char in "<>"
               for value in variants.values() for char in value):
            raise ValueError("Provide plain single-line publication copy")
        return variants

    @field_validator("public_url")
    @classmethod
    def public_https(cls, value):
        if value is not None:
            url = urlsplit(value)
            if (any(not 33 <= ord(char) <= 126 or char in "\\<>" for char in value)
                    or url.scheme != "https" or not _HOST.fullmatch(url.netloc)
                    or url.netloc.rsplit(".", 1)[-1] in {"localhost", "local", "internal", "test", "example", "invalid"}):
                raise ValueError("Choose a public HTTPS URL")
        return value

    def title_for(self, title, language):
        prefix = self.title_prefix_by_language.get(language)
        return f"{prefix} {title}" if title and prefix and len(prefix) + 1 + len(title) <= 100 else title

    def additions(self, language, existing_text):
        choices = (self.description_suffix_by_language.get(language), self.signature_by_language.get(language),
                   self.public_url)
        remaining = 5000 - len(existing_text)
        seen = {line.strip() for line in existing_text.splitlines()}
        accepted = []
        for value in choices:
            if value and value not in seen and len(value) + 2 <= remaining:
                accepted.append(value)
                seen.add(value)
                remaining -= len(value) + 2
        return accepted
