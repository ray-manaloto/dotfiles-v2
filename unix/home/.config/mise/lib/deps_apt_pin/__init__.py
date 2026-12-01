"""Schema-first apt pin resolver and TOML rewriter for container mise configs (`deps:apt-pin`)."""

from deps_apt_pin.rewriter import (
    APT_ARCH_TO_MISE_OS,
    AptPinConfigError,
    AptPinDowngradeError,
    dpkg_compare,
    is_exact_deb_version,
    parse_apt_pin_key,
    parse_config_apt_pins,
    plan_and_rewrite_file,
)

__all__ = [
    "APT_ARCH_TO_MISE_OS",
    "AptPinConfigError",
    "AptPinDowngradeError",
    "dpkg_compare",
    "is_exact_deb_version",
    "parse_apt_pin_key",
    "parse_config_apt_pins",
    "plan_and_rewrite_file",
]
