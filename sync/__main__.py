import argparse
import logging

from contracts import connect
from contracts.store import data_root

from .app import create_app
from .auth import Auth
from .graph import GraphSource
from .service import SyncService


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only OneDrive photo ingestion")
    parser.add_argument("--once", action="store_true", help="Run one sync cycle without starting HTTP")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8001)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    # HTTPX's informational request log includes signed CDN capability URLs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    root = data_root()
    # Validate the migrated schema even when sign-in is not configured yet.
    db = connect("sync")
    db.close()
    auth = Auth(root)
    source = GraphSource(auth)
    service = SyncService(source, root=root, auth=auth)
    if args.once:
        try:
            return 0 if service.run_once() else 1
        finally:
            source.client.close()
    app = create_app(auth, source, service)
    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
