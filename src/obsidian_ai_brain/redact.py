"""Local credential and PII redactor using pure Python standard library.

redact(text) -> (clean_text, hits) where hits lists matched rule names.
Original secrets are never returned or persisted.
"""
from __future__ import annotations

import re

_ID_WEIGHTS = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
_ID_CHECK = "10X98765432"


def _valid_cn_id(value: str) -> bool:
    upper = value.upper()
    if len(upper) != 18 or not upper[:17].isdigit():
        return False
    total = sum(int(ch) * weight for ch, weight in zip(upper[:17], _ID_WEIGHTS))
    return _ID_CHECK[total % 11] == upper[17]


_RULES = [
    (
        "pem_private_key",
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"),
        "[REDACTED:private_key]",
    ),
    (
        "openssh_key",
        re.compile(r"-----BEGIN OPENSSH PRIVATE KEY-----[\s\S]*?(?:-----END OPENSSH PRIVATE KEY-----|$)"),
        "[REDACTED:private_key]",
    ),
    ("anthropic_key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"), "[REDACTED:anthropic_key]"),
    ("openai_key", re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}"), "[REDACTED:api_key]"),
    (
        "github_token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})"),
        "[REDACTED:github_token]",
    ),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}"), "[REDACTED:google_key]"),
    ("google_oauth", re.compile(r"\bya29\.[0-9A-Za-z_\-]{20,}"), "[REDACTED:google_oauth]"),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED:aws_key]"),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"), "[REDACTED:slack_token]"),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"), "[REDACTED:jwt]"),
    ("bearer", re.compile(r"(?i)(\bBearer\s+)[A-Za-z0-9._~+/=\-]{16,}"), r"\1[REDACTED:bearer]"),
    (
        "auth_header",
        re.compile(r"(?i)((?:authorization|x-api-key|api-key|x-auth-token)\s*[:=]\s*[\"']?)(?!\[REDACTED)[^\s\"',;]{12,}"),
        r"\1[REDACTED:auth_header]",
    ),
    ("cookie_header", re.compile(r"(?im)^(\s*(?:set-)?cookie\s*:\s*).+$"), r"\1[REDACTED:cookie]"),
    (
        "cookie_kv",
        re.compile(
            r"(?i)((?:session(?:id|_token)?|sessionToken|__Secure-[\w.\-]+|cf_clearance|csrftoken|sid)\s*[=:]\s*[\"']?)"
            r"[A-Za-z0-9%._\-]{16,}"
        ),
        r"\1[REDACTED:session]",
    ),
    (
        "secret_kv",
        re.compile(
            r"(?i)(\b(?:password|passwd|pwd|passcode|secret|client_secret|api[_-]?key|access[_-]?token|"
            r"refresh[_-]?token|auth[_-]?token|private[_-]?key|experimental_bearer_token|token)\b[\"']?\s*[:=]\s*[\"']?)"
            r"(?!\[REDACTED)(?![\s\"']*(?:null|none|true|false|\$\{|<|\*{3}|x{3}))([^\s\"',;}{]{6,})"
        ),
        r"\1[REDACTED:secret]",
    ),
    ("url_credentials", re.compile(r"(\b[a-z][a-z0-9+.\-]*://)([^/\s:@]+):([^/\s@]+)@"), r"\1[REDACTED:user]:[REDACTED:pass]@"),
    ("otp_code", re.compile(r"(验证码|校验码|动态码)\s*[:：是为]?\s*\d{4,8}"), r"\1[REDACTED:otp]"),
]

_CN_ID = re.compile(r"(?<![0-9A-Za-z])(\d{17}[\dXx])(?![0-9A-Za-z])")
_CN_PHONE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
_BANK = re.compile(r"(?<!\d)(62\d{14,17})(?!\d)")


def _luhn(number: str) -> bool:
    total, alt = 0, False
    for ch in reversed(number):
        digit = int(ch)
        if alt:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
        alt = not alt
    return total % 10 == 0


def redact(text: str) -> tuple[str, list[str]]:
    """Return redacted text along with a list of rule names triggered."""
    if not text:
        return text, []
    hits: list[str] = []
    for name, pattern, replacement in _RULES:
        updated, count = pattern.subn(replacement, text)
        if count:
            hits.extend([name] * count)
            text = updated

    def _id_repl(match: re.Match[str]) -> str:
        if _valid_cn_id(match.group(1)):
            hits.append("cn_id_number")
            return "[REDACTED:cn_id]"
        return match.group(0)

    text = _CN_ID.sub(_id_repl, text)

    def _phone_repl(match: re.Match[str]) -> str:
        hits.append("cn_phone")
        raw = match.group(1)
        return raw[:3] + "****" + raw[-4:]

    text = _CN_PHONE.sub(_phone_repl, text)

    def _bank_repl(match: re.Match[str]) -> str:
        if _luhn(match.group(1)):
            hits.append("bank_card")
            return "[REDACTED:bank_card]"
        return match.group(0)

    text = _BANK.sub(_bank_repl, text)
    return text, hits
