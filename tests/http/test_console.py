"""验证部署后的控制台入口及 API 路由隔离。"""

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from mnemotrace.runtime_settings import RuntimeSettings
from mnemotrace.server.app import create_app
from mnemotrace.server.settings import Settings

_HTML = '<!doctype html><div id="root"></div>'


@pytest.fixture
def anyio_backend() -> str:
    """使用服务支持的 asyncio 后端。"""
    return "asyncio"


@pytest.fixture
def console_dir(tmp_path: Path) -> Path:
    """创建与前端构建输出同构的测试文件。"""
    (tmp_path / "index.html").write_text(_HTML, encoding="utf-8")
    (tmp_path / "theme-init.js").write_text("// theme", encoding="utf-8")
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "index-demo.js").write_text("// bundle", encoding="utf-8")
    return tmp_path


@pytest.mark.anyio
async def test_console_serves_entry_deep_links_and_assets(console_dir: Path) -> None:
    """入口、浏览器直达页面及静态资源通过同一个服务访问。"""
    app = create_app(
        Settings(RuntimeSettings("dbname=unused")), console_dir=console_dir
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        for path in ("/", "/login", "/conversations"):
            response = await client.get(path, headers={"Accept": "text/html"})
            assert response.status_code == 200
            assert response.text == _HTML
            assert response.headers["content-type"].startswith("text/html")
            assert response.headers["cache-control"] == "no-cache"

        login = await client.head("/login")
        assert login.status_code == 200 and login.content == b""
        for path, code in (
            ("/theme-init.js", "// theme"),
            ("/assets/index-demo.js", "// bundle"),
        ):
            response = await client.get(path)
            assert response.text == code
            assert "javascript" in response.headers["content-type"]
            assert response.headers["x-content-type-options"] == "nosniff"
            cached = await client.get(
                path, headers={"If-None-Match": response.headers["etag"]}
            )
            assert cached.status_code == 304


@pytest.mark.anyio
async def test_console_keeps_api_and_missing_assets_out_of_spa(
    console_dir: Path,
) -> None:
    """浏览器的 HTML 请求也保留 API 状态码和资源不存在的响应。"""
    app = create_app(
        Settings(RuntimeSettings("dbname=unused")), console_dir=console_dir
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        browser = {"Accept": "text/html"}
        for path in (
            "/v1",
            "/v1/missing",
            "/assets/missing",
            "/missing.css",
            "/docs",
            "/%2e%2e/pyproject.toml",
        ):
            response = await client.get(path, headers=browser)
            assert response.status_code == 404
            assert response.headers["content-type"] == "application/problem+json"
        assert (await client.get("/v1/me", headers=browser)).status_code == 401
        assert (await client.post("/v1/me", headers=browser)).status_code == 405
        assert (await client.get("/livez", headers=browser)).status_code == 200
        assert "/v1/me" in (await client.get("/openapi.json")).json()["paths"]
        assert "/login" not in app.openapi()["paths"]


def test_console_requires_a_built_entry(tmp_path: Path) -> None:
    """启动时明确报告缺失的控制台构建入口。"""
    with pytest.raises(ValueError, match="index.html"):
        create_app(Settings(RuntimeSettings("dbname=unused")), console_dir=tmp_path)
