"""Parse the visible text of the OpenAI billing overview page (stdlib only).

Reads ``{"url": ..., "text": ...}`` (document.body.innerText) as JSON on stdin and prints one JSON line:
``{ok, total_usd, next_expiry_usd, next_expiry_at, read_at}`` or ``{ok: false, error}``. It fails closed on a
sign-in page, a layout that does not match, or more than one candidate number, and never echoes page text.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, datetime
from urllib.parse import urlsplit

PAGE_HOST = "platform.openai.com"
PAGE_PATH = "/settings/organization/billing/overview"
AMOUNT = r"\$([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})|[0-9]+(?:\.[0-9]{2}))"
BALANCE = re.compile(r"API credit balance[ \t]*\n[ \t]*" + AMOUNT + r"[ \t]*(?:\n|$)")
EXPIRY = re.compile(
    r"Next expiration:[ \t]*" + AMOUNT + r" on ([A-Z][a-z]{2} [0-9]{1,2}, [0-9]{4})"
)


def _fail(message: str) -> dict:
    return {"ok": False, "error": message}


def _usd(raw: str) -> float:
    return float(raw.replace(",", ""))


def parse(url: object, text: object, now: datetime | None = None) -> dict:
    if not isinstance(url, str) or not isinstance(text, str):
        return _fail("page read has no url or text")
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.hostname != PAGE_HOST
        or parts.path.rstrip("/") != PAGE_PATH
    ):
        return _fail(
            "not the billing overview page (is Chrome signed in to platform.openai.com?)"
        )
    if text.count("API credit balance") != 1:
        return _fail(
            "billing overview layout changed: expected one 'API credit balance' label"
        )
    balances = BALANCE.findall(text)
    if len(balances) != 1:
        return _fail(
            "billing overview layout changed: no single balance amount under the label"
        )
    total = _usd(balances[0])
    expiries = EXPIRY.findall(text)
    if len(expiries) > 1:
        return _fail(
            "billing overview layout changed: more than one next-expiration line"
        )
    expiry_usd = expiry_at = None
    if expiries:
        raw_usd, raw_date = expiries[0]
        try:
            expiry_at = datetime.strptime(raw_date, "%b %d, %Y").date().isoformat()
        except ValueError:
            return _fail("billing overview layout changed: unparsable expiration date")
        expiry_usd = _usd(raw_usd)
    elif total > 0:
        return _fail(
            "billing overview layout changed: balance shown without a next-expiration line"
        )
    stamp = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")
    return {
        "ok": True,
        "total_usd": total,
        "next_expiry_usd": expiry_usd,
        "next_expiry_at": expiry_at,
        "read_at": stamp[:-3] + "Z",
    }


def main() -> int:
    try:
        page = json.load(sys.stdin)
        result = parse(page.get("url"), page.get("text"))
    except (ValueError, AttributeError):
        result = _fail("page read was not valid JSON")
    sys.stdout.write(json.dumps(result, separators=(",", ":")) + "\n")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
