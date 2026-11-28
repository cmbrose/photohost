import threading
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException

from .auth import AuthenticationRequired, ConfigurationRequired


def create_app(auth=None, source=None, service=None, *, configuration_error=None):
    @asynccontextmanager
    async def lifespan(app):
        thread = None
        if service:
            thread = threading.Thread(target=service.run, daemon=True)
            thread.start()
        yield
        if service:
            service.stop.set()
            service.request_sync()
        if thread:
            thread.join(timeout=5)

    app = FastAPI(title="PhotoHost internal sync", lifespan=lifespan)

    def require_configuration():
        if configuration_error or auth is None or source is None:
            raise HTTPException(503, configuration_error or "OneDrive is not configured")

    @app.post("/internal/auth/device-code")
    def device_code():
        require_configuration()
        try:
            return auth.begin()
        except ConfigurationRequired as error:
            raise HTTPException(503, str(error)) from error
        except AuthenticationRequired as error:
            raise HTTPException(401, str(error)) from error
        except Exception as error:
            raise HTTPException(502, "OneDrive sign-in is unavailable") from error

    def graph_call(action, unavailable):
        require_configuration()
        try:
            return action()
        except ConfigurationRequired as error:
            raise HTTPException(503, str(error)) from error
        except AuthenticationRequired as error:
            raise HTTPException(401, str(error)) from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        except httpx.HTTPStatusError as error:
            if error.response.status_code in (403, 404):
                raise HTTPException(404, "The OneDrive folder was not found or is not shared with "
                                         "this account") from error
            raise HTTPException(502, unavailable) from error
        except Exception as error:
            raise HTTPException(502, unavailable) from error

    @app.get("/internal/folders")
    def folders(parent: str | None = None, drive_id: str | None = None,
                parent_path: str | None = None, shared: bool = False):
        if shared:
            return graph_call(lambda: {"folders": source.shared_folders()},
                              "Folders shared with you are unavailable")
        return graph_call(lambda: {"folders": source.list_folders(parent, drive_id, parent_path)},
                          "OneDrive folder listing is unavailable")

    @app.get("/internal/shared-folder")
    def shared_folder(url: str):
        return graph_call(lambda: {"folder": source.resolve_share(url)},
                          "The OneDrive sharing link could not be resolved")

    @app.post("/internal/sync", status_code=202)
    def sync_now():
        if service is None:
            raise HTTPException(503, "Sync service is not running")
        service.request_sync()
        return {"requested": True}

    @app.get("/internal/health")
    def health():
        return {"service": "sync"}

    return app
