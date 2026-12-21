"""Parse the visible text of the OpenAI billing overview page (stdlib only).

Reads ``{"url": ..., "text": ...}`` (document.body.innerText) as JSON on stdin and prints one JSON line:
``{ok, total_usd, next_expiry_usd, next_expiry_at, read_at}`` or ``{ok: false, error}``. It fails closed on a
sign-in page, a layout that does not match, or more than one candidate number, and never echoes page text.
"""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime
from urllib.parse import urlsplit

PAGE_HOST = "platform.openai.com"
PAGE_PATH = "/settings/organization/billing/overview"
AMOUNT = r"(-?)\$([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})|[0-9]+(?:\.[0-9]{2}))"
BALANCE = re.compile(
    r"^API credit balance[ \t]*\n[ \t]*" + AMOUNT + r"[ \t]*$", re.MULTILINE
)
EXPIRY = re.compile(
    r"^Next expiration:[ \t]*"
    + AMOUNT.replace("(-?)", "()")
    + r" on ([A-Z][a-z]{2} [0-9]{1,2}, [0-9]{4})(?:\.(?:[ \t]+View credit grants)?)?[ \t]*$",
    re.MULTILINE,
)


def _fail(message: str) -> dict:
    return {"ok": False, "error": message}


def _usd(sign: str, raw: str) -> float:
    return float(sign + raw.replace(",", ""))


def parse(url: object, text: object) -> dict:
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
    if len(re.findall(r"API credit balance", text)) != 1:
        return _fail(
            "billing overview layout changed: expected one 'API credit balance' label"
        )
    balances = BALANCE.findall(text)
    if len(balances) != 1:
        return _fail(
            "billing overview layout changed: no single balance amount under the label"
        )
    total = _usd(*balances[0])
    labels = text.count("Next expiration:")
    expiries = EXPIRY.findall(text)
    if labels > 1 or len(expiries) != labels:
        return _fail(
            "billing overview layout changed: more than one next-expiration line"
        )
    expiry_usd = expiry_at = None
    if expiries:
        raw_sign, raw_usd, raw_date = expiries[0]
        try:
            expiry_at = datetime.strptime(raw_date, "%b %d, %Y").date().isoformat()
        except ValueError:
            return _fail("billing overview layout changed: unparsable expiration date")
        expiry_usd = _usd(raw_sign, raw_usd)
        if expiry_usd > total:
            return _fail(
                "billing overview layout changed: expiring amount exceeds the balance"
            )
    elif total > 0:
        return _fail(
            "billing overview layout changed: balance shown without a next-expiration line"
        )
    now = time.time()
    stamp = (
        time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now))
        + f".{int(now % 1 * 1000):03d}Z"
    )
    return {
        "ok": True,
        "total_usd": total,
        "next_expiry_usd": expiry_usd,
        "next_expiry_at": expiry_at,
        "read_at": stamp,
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
