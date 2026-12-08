"""Run the reference stub backend: python -m e2e.mock --db PATH [--port 0]."""

from __future__ import annotations

import argparse
import json
import sys

from .app import make_server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m e2e.mock",
        description="Reference stub of the S2-CRM / S2-IAM / S2-SPACE endpoints.",
    )
    parser.add_argument("--db", required=True, help="SQLite file used as the stub database")
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: loopback)")
    parser.add_argument("--port", type=int, default=0, help="0 picks a free port")
    parser.add_argument(
        "--token",
        default="e2e-stub-token",
        help="bearer token the tooling must send; the same value goes into E2E_API_TOKEN",
    )
    parser.add_argument(
        "--print-json",
        action="store_true",
        help="print the listening URL as JSON (used by scripts and tests)",
    )
    args = parser.parse_args(argv)

    server = make_server(args.db, token=args.token, host=args.host, port=args.port)
    url = server.base_url
    if args.print_json:
        print(json.dumps({"base_url": url, "token": args.token, "db": args.db}), flush=True)
    else:
        print("stub backend listening on %s" % url, flush=True)
        print("token: %s" % args.token, flush=True)
        print("database: %s" % args.db, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.store.close()
    return 0


if __name__ == "__main__":  # pragma: no cover - module entry point
    sys.exit(main())
