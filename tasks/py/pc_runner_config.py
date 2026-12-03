"""Validate pc's declared production slots against systemd before commit."""

import configparser
import json
import re
import sys
import tomllib
from pathlib import Path


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate runner config key: {key}")
        result[key] = value
    return result


def memory_bytes(value, units):
    if not isinstance(value, str):
        raise ValueError("memory limit must be a string")
    match = re.fullmatch(rf"([1-9][0-9]*)([{units}]?)", value)
    if not match:
        raise ValueError(f"invalid memory limit: {value!r}")
    return int(match[1]) * 1024 ** (
        "kmgt".find(match[2].lower()) + 1 if match[2] else 0
    )


def check(base):
    assets = base / "assets/pc"
    config = json.loads(
        (assets / "runner.json").read_text(), object_pairs_hook=unique_keys
    )
    services = tomllib.loads((base / "config.pc.toml").read_text())["bootstrap"][
        "services"
    ]
    enabled = {
        name.removeprefix("gha-slot@").removesuffix(".service")
        for name, service in services.items()
        if name.startswith("gha-slot@") and service.get("enabled") is True
    }
    slots = config["slots"]
    if enabled != slots.keys():
        raise ValueError(
            f"enabled services and configured slots differ: {sorted(enabled ^ slots.keys())}"
        )
    default = config["defaults"]["memory"]
    if memory_bytes(default, "kmg") > 6 * 1024**3:
        raise ValueError("default runner memory exceeds 6 GiB")
    total = sum(
        memory_bytes(slot.get("memory", default), "kmg") for slot in slots.values()
    )
    unit = configparser.ConfigParser(interpolation=None)
    unit.optionxform = lambda optionstr: optionstr
    unit.read_string((assets / "ghajobs.slice").read_text())
    limit = memory_bytes(unit["Slice"]["MemoryMax"], "KMGT")
    if total > limit:
        raise ValueError(
            f"runner caps ({total} bytes) exceed slice MemoryMax ({limit} bytes)"
        )
    sys.stdout.write(f"{len(slots)} slots reserve {total} of {limit} bytes\n")


if __name__ == "__main__":
    try:
        check(Path("unix/home/.config/mise"))
    except (ValueError, KeyError, OSError, TypeError, configparser.Error) as error:
        sys.exit(f"pc-runner-config: {error}")
