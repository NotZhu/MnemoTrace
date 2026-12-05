"""在 HTTP 服务的根路径托管构建后的控制台。"""

from pathlib import Path

from fastapi import FastAPI
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send

_SERVER_PATHS = {"v1", "livez", "readyz", "openapi.json", "docs", "redoc"}
_ASSET_DIRECTORIES = {"assets", "licenses"}


class _ConsoleFiles(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            response = await super().get_response(path, scope)
        except HTTPException as exc:
            parts = Path(path).parts
            accept = Headers(scope=scope).get("accept", "")
            is_navigation = (
                bool(parts)
                and parts[0] not in _ASSET_DIRECTORIES
                and not Path(path).suffix
                and any(
                    media.split(";", 1)[0].strip().lower() == "text/html"
                    for media in accept.split(",")
                )
            )
            if exc.status_code != 404 or (
                path not in {".", "login"} and not is_navigation
            ):
                raise
            response = await super().get_response("index.html", scope)
            response.headers.add_vary_header("Accept")
        # 入口和未带版本的脚本会随部署更新；复用已有 ETag 进行重新验证。
        response.headers["Cache-Control"] = "no-cache"
        return response


def install_console(app: FastAPI, directory: Path) -> None:
    """在 API 和健康路由匹配完成后处理控制台请求。"""
    if not (directory / "index.html").is_file():
        raise ValueError("控制台构建目录缺少 index.html")
    files = _ConsoleFiles(directory=directory)
    default = app.router.default

    async def serve_console(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] in {"GET", "HEAD"}:
            parts = Path(files.get_path(scope)).parts
            if not parts or parts[0] not in _SERVER_PATHS:
                await files(scope, receive, send)
                return
        await default(scope, receive, send)

    app.router.default = serve_console
