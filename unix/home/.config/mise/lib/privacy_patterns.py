"""What never goes into a report: home folders, tailnet names and tokens (stdlib only)."""

import re

USERS_PATH_RE = re.compile(r"/Users/[A-Za-z0-9._-]+")
HOME_PATH_RE = re.compile(r"/home/[A-Za-z0-9._-]+")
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

# For redact() only: the patterns above also decide what the publication gate refuses.
_HOME_BUT_REPO_RE = re.compile(
    r"(?:(?<!\bunix)/home/|/home/(?!\.))[A-Za-z0-9._-]+"  # `unix/home/.config` is a folder of this repo
)
_ENCODED_HOME_RE = re.compile(r"-(?:Users|home)-[A-Za-z0-9._]+")
_TAILNET_RE = re.compile(
    r"\b(?:[A-Za-z0-9-]+\.)+ts\.net\b"
    r"|\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2}\b",
    re.IGNORECASE,
)
# The word after `://`, matched once, so a long hostile word costs no more than a short one.
_URL_REST_RE = re.compile(r"(?<=://)\S+")
_MORE_TOKENS_RE = re.compile(
    r"\bdp\.(?:ct|pt|sa|scim|audit)\.[A-Za-z0-9_.-]{4,}\b"
    r"|\bAGE-SECRET-KEY-[A-Z0-9]+"
    r"|\bnpm_[A-Za-z0-9]{8,}\b"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]*)?"  # JWT
    r"|\bBasic\s+[A-Za-z0-9+/=]{16,}"
)


def _mask_url(word: re.Match[str]) -> str:
    """An address with `@`, `?` or `#` can hold a secret anywhere after `://`: all of it goes (D524, #1654)."""
    return "<redacted>" if set("@?#") & set(word[0]) else word[0]


def redact(text: str) -> str:
    """`text` of a local report without home folders, tailnet names and the token shapes known here."""
    from project_harness_overrides import redact as redact_credentials

    for pattern, instead in (
        (USERS_PATH_RE, "~"),
        (_HOME_BUT_REPO_RE, "~"),
        (_ENCODED_HOME_RE, "-~"),
        (SECRET_TOKEN_RE, "<redacted>"),
        (_MORE_TOKENS_RE, "<redacted>"),
        (_TAILNET_RE, "<tailnet-host>"),
        # Last: it takes a whole word, and a `Bearer` in that word has to be seen first.
        (_URL_REST_RE, _mask_url),
    ):
        text = pattern.sub(instead, text)
    return redact_credentials(text)
