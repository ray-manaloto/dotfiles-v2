#!/bin/sh
# Known-bad canary writer: always refuses, so pwf-plan-close must fail.
printf '[canary] phase-status refused\n' >&2
exit 1
