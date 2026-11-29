"""Container healthcheck hook (placeholder).

Will later verify the bot's gateway heartbeat (e.g. a recently touched file in /data).
For now it always reports healthy.
"""

from __future__ import annotations

import sys


def main() -> int:
    return 0


if __name__ == "__main__":
    sys.exit(main())
