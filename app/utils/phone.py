"""Phone number normalisation to E.164 (India-first, but accepts any +CC number)."""

from __future__ import annotations

import re

_E164 = re.compile(r"^\+[1-9]\d{7,14}$")


def normalize_phone(raw: str, default_country_code: str = "91") -> str:
    """Return E.164 or raise ValueError.

    Accepts: +919876543210, 919876543210, 09876543210, 9876543210,
    with spaces, dashes, dots or brackets.
    """
    s = re.sub(r"[\s\-().]", "", (raw or "").strip())
    if s.startswith("00"):
        s = "+" + s[2:]
    if not s.startswith("+"):
        if not s.isdigit():
            raise ValueError("phone number contains invalid characters")
        if len(s) == 11 and s.startswith("0"):  # 0 + 10-digit national number
            s = "+" + default_country_code + s[1:]
        elif len(s) == 10:
            s = "+" + default_country_code + s
        elif len(s) == 12 and s.startswith(default_country_code):
            s = "+" + s
        else:
            raise ValueError("phone number must include a country code or be a 10-digit national number")
    if not _E164.match(s):
        raise ValueError("phone number is not a valid international (E.164) number")
    if s.startswith("+91") and (len(s) != 13 or s[3] not in "6789"):
        raise ValueError("Indian mobile numbers must have 10 digits starting with 6-9")
    return s
