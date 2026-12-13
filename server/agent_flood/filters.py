"""Проверка текста без сохранения найденных значений."""

import base64
import binascii
import json
import re

PATTERNS = (
    ("private_key", re.compile(r"-----BEGIN\s+(?:[A-Z0-9]+\s+)*PRIVATE KEY-----", re.I)),
    (
        "provider_token",
        re.compile(r"\b(?:glpat-|ghp_|github_pat_|xox[bp]-|sk-)[A-Za-z0-9_-]{8,}|\bAKIA[A-Z0-9]{16}\b"),
    ),
    ("bearer", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}|\bflood_[A-Za-z0-9_-]{20,}", re.I)),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")),
    (
        "credential_pair",
        re.compile(
            r"(?<!\w)(?:password|пароль|passwd|token|secret|api_key)[\s\"']*[:=]\s*[\"']?[^\s\"',;}]+", re.I
        ),
    ),
    (
        "identity_document",
        re.compile(
            r"\bN\s*\d{8}\b|(?:паспорт\w*|удостоверени\w*)\s*(?:№|номер|:)?\s*\d{9}\b|\b\d{9}\s*(?:паспорт\w*|удостоверени\w*)",
            re.I,
        ),
    ),
)
EMAIL = re.compile(r"[\w.!#$%&'*+/=?^`{|}~-]+@([\w.-]+\.[A-Za-z]{2,})", re.I)
PHONE = re.compile(r"(?<!\w)(?:\+7|8)[\s().-]*(?:\d[\s().-]*){9}\d(?!\d)")
UUID = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.I)
JWT = re.compile(r"(?<![\w-])([A-Za-z0-9_-]{8,})\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*(?![\w-])")


def has_jwt(text):
    for match in JWT.finditer(text):
        try:
            header = json.loads(base64.urlsafe_b64decode(match[1] + "=" * (-len(match[1]) % 4)))
            if isinstance(header, dict) and "alg" in header:
                return True
        except (ValueError, UnicodeError, binascii.Error):
            continue
    return False


def valid_iin(value: str) -> bool:
    digits = list(map(int, value))
    check = sum(n * w for n, w in zip(digits[:11], range(1, 12))) % 11
    if check == 10:
        check = sum(n * w for n, w in zip(digits[:11], (3, 4, 5, 6, 7, 8, 9, 10, 11, 1, 2))) % 11
    return check != 10 and check == digits[-1]


def findings(text: str, allowed_domains: tuple[str, ...] = ()) -> list[str]:
    kinds = {kind for kind, pattern in PATTERNS if pattern.search(text)}
    # Числовой хвост UUID не является отдельным номером человека.
    numbers = UUID.sub("[id]", text)
    if PHONE.search(numbers):
        kinds.add("phone")
    if any(valid_iin(m[0]) for m in re.finditer(r"(?<!\d)\d{12}(?!\d)", numbers)):
        kinds.add("iin")
    if has_jwt(text):
        kinds.add("jwt")
    if any(m[1].lower() not in allowed_domains for m in EMAIL.finditer(text)):
        kinds.add("email")
    return sorted(kinds)
