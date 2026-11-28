from pathlib import Path
from uuid import UUID

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, RedirectResponse

from app.web_auth import KB_WEB_PATH, PRIVATE_HEADERS


WEB_DIRECTORY = Path(__file__).with_name("web")
WEB_ASSETS = {
    "kb.css": "text/css",
    "kb.js": "text/javascript",
    "kb-ui.js": "text/javascript",
    "kb-icons.svg": "image/svg+xml",
    "geist-1.7.0.woff2": "font/woff2",
    "sha256-worker.mjs": "text/javascript",
    "vendor/js-sha256-1.0.0/core.mjs": "text/javascript",
    "vendor/js-sha256-1.0.0/shared.mjs": "text/javascript",
}
WEB_HEADERS = {
    **PRIVATE_HEADERS,
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; worker-src 'self'; style-src 'self'; connect-src 'self' https:; "
        "font-src 'self'; img-src 'self'; media-src 'self'; frame-src 'self'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
}


def register_web(app: FastAPI) -> None:
    @app.get("/")
    def home() -> RedirectResponse:
        return RedirectResponse(KB_WEB_PATH, headers=PRIVATE_HEADERS)

    @app.get(KB_WEB_PATH)
    @app.get(f"{KB_WEB_PATH}/items/{{item_id}}")
    def library(item_id: UUID | None = None) -> FileResponse:
        return FileResponse(WEB_DIRECTORY / "index.html", media_type="text/html", headers=WEB_HEADERS)

    @app.get(f"{KB_WEB_PATH}/assets/{{asset:path}}")
    def static_asset(asset: str) -> FileResponse:
        media_type = WEB_ASSETS.get(asset)
        if media_type is None:
            raise HTTPException(status_code=404)
        return FileResponse(WEB_DIRECTORY / asset, media_type=media_type, headers=WEB_HEADERS)
