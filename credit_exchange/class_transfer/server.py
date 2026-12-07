"""HTTP server entrypoint."""
from __future__ import annotations

import argparse

from .httpapp import serve


def main() -> None:
    ap = argparse.ArgumentParser(description="group class-transfer API")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8082)
    ap.add_argument("--db", default="data/class_transfer.db")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    server = serve(args.host, args.port, args.db, echo=not args.quiet)
    print(f"listening on http://{args.host}:{args.port} (db={args.db})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
