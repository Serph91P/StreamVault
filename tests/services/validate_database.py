#!/usr/bin/env python
"""Retired entry point for standalone database validation."""

import sys

NOTICE = (
    "This database validation tool is retired; it cannot inspect or change the database.\n"
    "See tests/test_migration_foundation.py for migration tests.\n"
    "Only -h or --help on its own is supported."
)


def main() -> int:
    if sys.argv[1:] in (["-h"], ["--help"]):
        print(NOTICE)
        return 0
    print(NOTICE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
