"""What never goes into a report: home folders, tailnet names and tokens (stdlib only)."""

import re

USERS_PATH_RE = re.compile(r"/Users/[A-Za-z0-9._-]+")
# Not `unix/home/`, a folder of this repo.
HOME_PATH_RE = re.compile(r"(?<!unix)/home/[A-Za-z0-9._-]+")
TS_NET_HOST_RE = re.compile(
    r"\b[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\.ts\.net\b", re.IGNORECASE
)
SECRET_TOKEN_RE = re.compile(
    r"(?:"
    r"\bgh[pousr]_[A-Za-z0-9_]{4,}\b"
    r"|\bgithub_pat_[A-Za-z0-9_]{4,}\b"
    r"|\bsk-[A-Za-z0-9_-]{6,}\b"
    r"|\btskey-[A-Za-z0-9_-]{4,}\b"
    r"|\bdp\.st\.[A-Za-z0-9_.-]{4,}\b"
    r"|\bxox[baprs]-[A-Za-z0-9-]{4,}\b"
    r"|\bBearer\s+[A-Za-z0-9._~+/=-]{4,}"
    r"|(?<=://)[^/\s:@\"']+?:[^/\s@\"']+?(?=@)"
    r")"
)


def redact(text: str) -> str:
    """`text` without them."""
    text = HOME_PATH_RE.sub("~", USERS_PATH_RE.sub("~", text))
    return TS_NET_HOST_RE.sub("<tailnet-host>", SECRET_TOKEN_RE.sub("<redacted>", text))
