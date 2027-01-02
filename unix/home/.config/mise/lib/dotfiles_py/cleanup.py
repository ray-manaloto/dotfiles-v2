import os
from collections.abc import Mapping


def cleanup_limit(name: str, env: Mapping[str, str] | None = None) -> int:
    value = (os.environ if env is None else env).get(name, "")
    if not value.isascii() or not value.isdecimal() or value.startswith("0"):
        raise ValueError(f"Invalid {name}. No files uploaded or deleted.")
    return int(value)
