"""Redaction shared by stored logs, public errors and diagnostic exports."""
import json
import re
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from .douyin_content import activity_author, is_douyin_url

REDACTED = "[REDACTED]"
_SECRET = re.compile(r"cookie|authorization|token|password|passwd|secret|session(?:id)?|api[-_]?key|access[-_]?key|auth[-_]?key|credential|signature", re.I)
_COOKIE_NAMES = re.compile(r"^(?:SUB|SUBP|SESSDATA|ttwid|sid_guard|uid_tt|uid_tt_ss|sessionid_ss)$", re.I)
_SHARE_PRIVATE = {
    "share_sign", "share_track_info", "share_extra_params", "social_share_user_id", "ug_share_id",
    "did", "iid", "device_id", "install_id", "cdid", "openudid", "u_code", "sec_user_id", "x-bogus", "x-gnarly",
}
_URL = re.compile(r"https?://[^\s<>\"']+", re.I)
_BEARER = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+", re.I)
# Scan a bounded key only at its boundary, then classify it in Python. Searching
# for a secret substring after an unbounded key prefix causes quadratic work on
# long plain log lines (and can stop the event loop before it reaches the cap).
_KEY = re.compile(r"(?<![\w.-])[\"']?(?P<name>[\w.-]{1,128})[\"']?\s*[:=]\s*", re.I)
_VALUE = re.compile(r"\[REDACTED\]|\"[^\"]*\"|'[^']*'|[^\s,;&}\]]+")
_HEADER = re.compile(r"(?im)(\b(?:set-cookie|cookie|authorization|proxy-authorization)\s*:\s*)[^\r\n]+")
_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\)[^\r\n\"'<>|]+")


def _nested_secret(value):
    # parse_qsl already decoded one level. Bound further decoding of wrapped links.
    for _ in range(3):
        if _BEARER.search(value) or any(_secret_key(m['name']) for m in _KEY.finditer(value)):
            return True
        if '://' in value and urlsplit(value).username is not None:
            return True
        if '%' not in value:
            break
        value = unquote(value)
    return False


def _url(match):
    value = match.group(0)
    try:
        parts = urlsplit(value)
        netloc = parts.netloc.rsplit("@", 1)[-1]
        douyin = is_douyin_url(value)
        fields = []
        for key, item in parse_qsl(parts.query, keep_blank_values=True):
            # Drop tracking data rather than disabling retries with a masked URL.
            if douyin and key.lower() in _SHARE_PRIVATE:
                continue
            if douyin and key == 'activity_info':
                author = activity_author(item)
                if not author:
                    continue
                item = json.dumps({'social_author_id': author})
            elif _secret_key(key) or _nested_secret(item):
                item = REDACTED
            fields.append((key, item))
        query = urlencode(fields).replace("%5BREDACTED%5D", REDACTED)
        fragment = REDACTED if _nested_secret(parts.fragment) else parts.fragment
        return urlunsplit((parts.scheme, netloc, parts.path, query, fragment))
    except ValueError:
        return "[INVALID URL]"


def redact_text(value: str, *, diagnostic: bool = False) -> str:
    text = _URL.sub(_url, str(value))
    text = _HEADER.sub(lambda m: m.group(1) + REDACTED, text)
    text = _redact_pairs(text)
    text = _BEARER.sub(lambda m: m.group(1) + " " + REDACTED, text)
    if diagnostic:
        text = _PATH.sub("[LOCAL PATH]", text)
        text = re.sub(r"(?<![:/])/(?:home|Users|tmp|mnt|media)/[^\s\"']+", "[LOCAL PATH]", text)
    return text


def _secret_key(key):
    return _SECRET.search(key) or _COOKIE_NAMES.fullmatch(key) or key.lower() in _SHARE_PRIVATE


def _redact_pairs(text):
    pieces, cursor = [], 0
    for match in _KEY.finditer(text):
        if match.start() < cursor or not _secret_key(match.group('name')):
            continue
        value = _VALUE.match(text, match.end())
        if value:
            pieces.extend((text[cursor:match.end()], REDACTED))
            cursor = value.end()
    pieces.append(text[cursor:])
    return ''.join(pieces)


def redact_value(value, *, diagnostic: bool = False):
    if isinstance(value, dict):
        return {str(k): REDACTED if _secret_key(str(k)) else redact_value(v, diagnostic=diagnostic)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_value(v, diagnostic=diagnostic) for v in value]
    if isinstance(value, str):
        return redact_text(value, diagnostic=diagnostic)
    return value


def redact_task_metadata(metadata):
    """Keep the generated subscription claim ID internally; it is not a credential."""
    result = redact_value(metadata or {})
    subscription = (metadata or {}).get("subscription", {})
    claim = subscription.get("claim_token") if isinstance(subscription, dict) else None
    if isinstance(claim, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", claim):
        result["subscription"]["claim_token"] = claim
    return result
