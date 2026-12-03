import argparse
import json
import logging
import signal

from contracts import connect
from contracts.store import data_root

from .app import create_app
from .auth import Auth, AuthenticationRequired
from .graph import GraphSource
from .service import SyncService


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only OneDrive photo ingestion")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Run one sync cycle without starting HTTP")
    mode.add_argument("--rehydrate-originals", action="store_true",
                      help="Operator-only exact-byte restore; all other writers must be stopped")
    mode.add_argument("--sign-in", action="store_true",
                      help="Complete device sign-in only, without starting sync, recovery or HTTP")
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
    if args.sign_in:
        try:
            print(json.dumps(auth.begin()), flush=True)
            auth.thread.join()
            auth.token()
            print(json.dumps({"signed_in": True}), flush=True)
            return 0
        except AuthenticationRequired:
            logging.error("Device sign-in did not authenticate the library's original account")
            return 1
    source = GraphSource(auth)
    service = SyncService(source, root=root, auth=auth)
    if args.rehydrate_originals:
        previous = {signum: signal.signal(signum, lambda *_: service.stop.set())
                    for signum in (signal.SIGTERM, signal.SIGINT)}
        try:
            result = service.rehydrate_originals()
            print(json.dumps(result, sort_keys=True), flush=True)
            return 0 if not result["remaining"] and not result["failed_restores"] else 1
        except AuthenticationRequired:
            logging.error("Rehydration paused: sign in to the original OneDrive account first")
            print(json.dumps({"error": "authentication_required"}), flush=True)
            return 1
        finally:
            source.client.close()
            for signum, handler in previous.items():
                signal.signal(signum, handler)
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
