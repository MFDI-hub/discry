from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timezone

import pytest

from discry.client_code import (
    CapturedAsset,
    ChannelCapture,
    logical_script_name,
    write_client_files,
)
from discry.config import Settings
from discry.models import ClientSurface
from discry.scraper import capture_channel


def _surface(channel: str = "stable") -> ClientSurface:
    return ClientSurface(channel=channel, build_number=1, version_hash="a" * 40)


def test_logical_script_name_drops_the_content_hash() -> None:
    settings = Settings()
    assert logical_script_name("/assets/web.0123abcd0123abcd.js", settings) == "web.js"
    assert logical_script_name("/assets/fast-connect.0123456789abcdef.js", settings) == (
        "fast-connect.js"
    )


def test_write_client_files_replaces_changes_and_drops_stale_files(tmp_path) -> None:
    settings = Settings()
    page = "<html>one</html>"
    scripts = (("/assets/web.0123abcd0123abcd.js", "var build = 1;\n"),)
    write_client_files(
        tmp_path,
        [ChannelCapture(surface=_surface(), page=page, scripts=scripts)],
        settings,
    )
    web = tmp_path / "client" / "stable" / "web.js"
    assert web.read_text(encoding="utf-8") == "var build = 1;\n"
    assert (tmp_path / "client" / "stable" / "app.html").read_text(encoding="utf-8") == page
    stamp = web.stat().st_mtime_ns
    (tmp_path / "client" / "stable" / "old.js").write_text("gone", encoding="utf-8")

    write_client_files(
        tmp_path,
        [ChannelCapture(surface=_surface(), page=page, scripts=scripts)],
        settings,
    )
    assert web.stat().st_mtime_ns == stamp
    assert not (tmp_path / "client" / "stable" / "old.js").exists()

    write_client_files(
        tmp_path,
        [
            ChannelCapture(
                surface=_surface(),
                page=page,
                scripts=(("/assets/web.ffffffffffffffff.js", "var build = 2;\n"),),
            )
        ],
        settings,
    )
    assert web.read_text(encoding="utf-8") == "var build = 2;\n"
    assert list(tmp_path.glob("client/stable/*.js")) == [web]


def test_save_client_false_writes_nothing(tmp_path) -> None:
    settings = Settings(save_client=False).validate()
    written = write_client_files(
        tmp_path,
        [ChannelCapture(surface=_surface(), page="<html></html>", scripts=())],
        settings,
    )
    assert written == []
    assert not (tmp_path / "client").exists()


def test_capture_still_downloads_scripts_when_the_page_is_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []
    html = (
        "<script>window.GLOBAL_ENV = {"
        '"BUILD_NUMBER":"12","VERSION_HASH":"' + ("d" * 40) + '","RELEASE_CHANNEL":"stable"'
        "}</script>"
        "capabilities:1767421,client_build_number:10012"
        '<script src="/assets/web.0123456789abcdef.js"></script>'
    )

    class Response:
        def __init__(self, text: str) -> None:
            self.text = text
            self.status_code = 200
            self.ok = True
            self.headers: dict[str, str] = {}

    def fake_get(url: str, settings: Settings) -> Response:
        del settings
        seen.append(url)
        if url.endswith("/app"):
            return Response(html)
        return Response("client code")

    monkeypatch.setattr("discry.scraper.request_get", fake_get)
    capture = asyncio.run(
        capture_channel(
            "stable",
            settings=Settings(save_client=True),
            scraped_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
    )
    assert capture.surface.build_number == 12
    assert capture.scripts == (("/assets/web.0123456789abcdef.js", "client code"),)
    assert seen[-1].endswith("/assets/web.0123456789abcdef.js")


def test_save_client_false_stops_once_the_surface_is_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    class Response:
        def __init__(self, text: str) -> None:
            self.text = text
            self.status_code = 200
            self.ok = True
            self.headers: dict[str, str] = {}

    def fake_get(url: str, settings: Settings) -> Response:
        del settings
        seen.append(url)
        if url.endswith("/app"):
            return Response(
                "<script>window.GLOBAL_ENV = {"
                '"BUILD_NUMBER":"12","VERSION_HASH":"' + ("d" * 40) + '"'
                "}</script>"
                "capabilities:1767421,client_build_number:10012"
                '<script src="/assets/web.0123456789abcdef.js"></script>'
            )
        raise AssertionError(url)

    monkeypatch.setattr("discry.scraper.request_get", fake_get)
    surface = asyncio.run(
        capture_channel("stable", settings=Settings(save_client=False).validate())
    ).surface
    assert surface.capabilities == 1767421
    assert seen == ["https://discord.com/app"]


def _asset(path: str, payload: bytes) -> CapturedAsset:
    base = path.rsplit("/", 1)[-1]
    stem, ext = base.rsplit(".", 1)
    name, digest = stem.rsplit(".", 1)
    return CapturedAsset(path, name, digest, ext, "https://discord.com" + path, payload)


def test_complete_snapshot_manifest_collision_and_incomplete_preservation(tmp_path) -> None:
    from discry.client_code import IncompleteClientCaptureError

    settings = Settings().validate()
    assets = (
        _asset("/assets/web.0123456789abcdef.js", b"web-one"),
        _asset("/assets/style.abcdef0123456789.css", b"\xff\x00css"),
        CapturedAsset(
            "/assets/other.1111111111111111.js", "other", "1111111111111111", "js", "u", b"other"
        ),
    )
    capture = ChannelCapture(_surface(), "<html></html>", assets=assets, asset_mode="complete")
    write_client_files(tmp_path, [capture], settings)
    root = tmp_path / "client" / "stable"
    manifest = json.loads((root / "client_manifest.json").read_text(encoding="utf-8"))
    assert manifest["complete"] is True and manifest["expected_assets"] == 3
    assert manifest["captured_assets"] == 3 and manifest["failed"] == []
    assert manifest["mode"] == "complete"
    assert len(manifest["files"]) == 4  # page plus three assets
    css = next(x for x in manifest["files"] if x["ext"] == "css")
    assert (root / "style.css").read_bytes() == b"\xff\x00css"
    assert css["sha256"] == hashlib.sha256(b"\xff\x00css").hexdigest()
    before = {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}
    bad = ChannelCapture(
        _surface(),
        "<html></html>",
        assets=(
            assets[0],
            CapturedAsset(
                "/assets/bad.2222222222222222.js",
                "bad",
                "2222222222222222",
                "js",
                "u",
                None,
                "HTTP 503",
            ),
        ),
        asset_mode="complete",
    )
    with pytest.raises(IncompleteClientCaptureError, match="1 of 2 assets failed"):
        write_client_files(tmp_path, [bad], settings)
    assert {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()} == before
    assert any(p.name.startswith(".") for p in tmp_path.rglob("*")) is False


def test_capture_downloads_recursive_css_js_and_reuses_linked_scripts(monkeypatch) -> None:
    seen: list[str] = []
    html = (
        '<script>window.GLOBAL_ENV = {"BUILD_NUMBER":"12","VERSION_HASH":"'
        + ("d" * 40)
        + '","RELEASE_CHANNEL":"stable"}</script>'
        '<script src="/assets/web.0123456789abcdef.js"></script>'
        '<link rel="stylesheet" href="/assets/style.abcdef0123456789.css">'
    )
    bodies = {
        "/assets/web.0123456789abcdef.js": b"var nested='/assets/nested.aaaaaaaaaaaaaaaa.js';",
        "/assets/style.abcdef0123456789.css": b"body{background:url('/assets/style2.bbbbbbbbbbbbbbbb.css')}",
        "/assets/nested.aaaaaaaaaaaaaaaa.js": b"nested",
        "/assets/style2.bbbbbbbbbbbbbbbb.css": b"\xffstyled",
    }

    class Response:
        def __init__(self, body: bytes) -> None:
            self.content = body
            self.text = body.decode("utf-8", errors="replace")
            self.status_code = 200
            self.ok = True
            self.headers: dict[str, str] = {}

    def fake_get(url: str, settings: Settings) -> Response:
        del settings
        seen.append(url)
        if url.endswith("/app"):
            return Response(html.encode())
        path = "/" + url.split("://", 1)[-1].split("/", 1)[-1]
        if path in bodies:
            return Response(bodies[path])
        raise AssertionError(url)

    monkeypatch.setattr("discry.scraper.request_get", fake_get)
    capture = asyncio.run(capture_channel("stable", settings=Settings().validate()))
    assert capture.complete and capture.asset_mode == "complete"
    paths = {a.path: a.payload for a in capture.assets}
    assert set(paths) == set(bodies)
    assert paths["/assets/style2.bbbbbbbbbbbbbbbb.css"] == b"\xffstyled"
    assert seen.count("https://discord.com/assets/web.0123456789abcdef.js") == 1
    assert len(seen) == 5


def test_client_opt_out_and_size_limit_validation() -> None:
    with pytest.raises(ValueError, match="client_max_asset_bytes"):
        Settings(client_max_asset_bytes=-1).validate()
    settings = Settings(
        save_client=True, save_client_assets=False, client_max_asset_bytes=10
    ).validate()
    assert settings.save_client_assets is False
    assert Settings().save_client_assets is True
