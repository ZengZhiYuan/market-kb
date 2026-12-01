from pathlib import Path
from urllib.parse import urlencode
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse

from app.web_auth import KB_WEB_PATH, PRIVATE_HEADERS


WEB_DIRECTORY = Path(__file__).with_name("web")
WEB_ASSETS = {
    "kb.css": "text/css",
    "kb.js": "text/javascript",
    "kb-ui.js": "text/javascript",
    "kb-ingest.js": "text/javascript",
    "identity.js": "text/javascript",
    "identity.css": "text/css",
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


def register_web(app: FastAPI, *, local_identity: bool = False) -> None:
    @app.get("/")
    def home() -> RedirectResponse:
        return RedirectResponse(KB_WEB_PATH, headers=PRIVATE_HEADERS)

    @app.get(KB_WEB_PATH)
    @app.get(f"{KB_WEB_PATH}/items/{{item_id}}")
    def library(request: Request, item_id: UUID | None = None):
        action = request.query_params.get("action")
        if local_identity and (item_id is not None or request.url.path == KB_WEB_PATH) and action in {"upload", "manage"}:
            target = {"action": action}
            if item_id is not None:
                target["itemId"] = str(item_id)
            for key in ("spaceId", "versionId"):
                if value := request.query_params.get(key):
                    target[key] = value
            return RedirectResponse(f"{KB_WEB_PATH}/workspace?{urlencode(target)}", status_code=303, headers=PRIVATE_HEADERS)
        if local_identity and request.url.path == KB_WEB_PATH:
            query = str(request.query_params)
            target = f"{KB_WEB_PATH}/workspace"
            return RedirectResponse(f"{target}?{query}" if query else target, status_code=303, headers=PRIVATE_HEADERS)
        page = "identity.html" if local_identity else "index.html"
        return FileResponse(WEB_DIRECTORY / page, media_type="text/html", headers=WEB_HEADERS)

    if local_identity:
        @app.get(f"{KB_WEB_PATH}/workspace")
        def workspace() -> FileResponse:
            return FileResponse(WEB_DIRECTORY / "index.html", media_type="text/html", headers=WEB_HEADERS)

        app.add_api_route(f"{KB_WEB_PATH}/login", library, methods=["GET"])
        app.add_api_route(f"{KB_WEB_PATH}/account", library, methods=["GET"])
        app.add_api_route(f"{KB_WEB_PATH}/admin/users", library, methods=["GET"])

    @app.get(f"{KB_WEB_PATH}/assets/{{asset:path}}")
    def static_asset(asset: str) -> FileResponse:
        media_type = WEB_ASSETS.get(asset)
        if media_type is None:
            raise HTTPException(status_code=404)
        return FileResponse(WEB_DIRECTORY / asset, media_type=media_type, headers=WEB_HEADERS)
