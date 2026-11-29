import os

import uvicorn
from uvicorn.config import LOGGING_CONFIG

if __name__ == "__main__":
    uvicorn.run("api.app:app", host=os.environ.get("PHOTOHOST_BIND", "0.0.0.0"), port=8000,
                uds="/run/photohost-api/api.sock" if os.environ.get("PHOTOHOST_SLOT") else None,
                log_config={**LOGGING_CONFIG, "loggers": {
                    **LOGGING_CONFIG["loggers"],
                    "api.app": {"handlers": ["default"], "level": "INFO", "propagate": False},
                }})
