"""Local development entrypoint for CiteShelf."""

import uvicorn

from backend.citeshelf.app import create_app
from backend.citeshelf.config import Settings

if __name__ == "__main__":
    settings = Settings.from_env()
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        log_level="info",
    )
