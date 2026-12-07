"""One real DB read through the sampler, without any loader or pipeline writes."""

import argparse
import json

from feta_prefilter.Sources.DomainRadarBenignSource import (
    DEFAULT_DSN_ENV,
    DomainRadarBenignSource,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn-env", default=DEFAULT_DSN_ENV)
    parser.add_argument("--max-probability", type=float, default=0.2)
    parser.add_argument("--window-minutes", type=int, default=15)
    parser.add_argument("--batch-size", type=int, default=10)
    parser.add_argument("--page-size", type=int, default=128)
    try:
        result = DomainRadarBenignSource(**vars(parser.parse_args())).sample()
    except Exception as exc:
        # Keep domain names, credentials and driver exception text out of stdout.
        print(
            json.dumps(
                {
                    "status": "error",
                    "kind": type(exc).__name__,
                    "sqlstate": getattr(exc, "pgcode", None),
                }
            )
        )
        return 1
    print(
        json.dumps(
            {
                "status": "ok",
                "dry_run": True,
                "scanned": result.scanned,
                "page_remaining": result.next_window.end is not None,
                "candidates": len(result.candidates),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
