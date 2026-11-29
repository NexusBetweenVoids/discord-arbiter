"""Entry point placeholder: loads configuration and exits. Bot logic is not implemented yet."""

from __future__ import annotations

import logging
import sys

from pydantic import ValidationError

from arbiter.config import Settings, build_info

log = logging.getLogger("arbiter")


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    version, commit = build_info()
    try:
        settings = Settings()  # type: ignore[call-arg]
    except ValidationError as exc:
        missing = ", ".join(str(e["loc"][0]).upper() for e in exc.errors())
        log.error("Invalid configuration (check .env): %s", missing)
        return 2
    logging.getLogger().setLevel(settings.log_level.upper())
    log.info(
        "Arbiter %s (%s): configuration loaded; bot not implemented yet, exiting.", version, commit
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
