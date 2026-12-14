# -*- coding: utf-8 -*-
from __future__ import annotations

import ast
import base64
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from mcp.types import CallToolResult, ImageContent, TextContent

PLUGIN_DIR = Path(__file__).resolve().parent
ASTRBOT_CORE = PLUGIN_DIR.parent.parent.parent
for p in (str(ASTRBOT_CORE), str(PLUGIN_DIR.parent)):
    if p not in sys.path:
        sys.path.insert(0, p)

from astrbot_plugin_web_image_search.main import (
    ENV_CACHE_DIR,
    MAX_PREVIEW_IMAGE_BYTES,
    WebImageSearchPlugin,
    _is_public_ip,
    _resolve_cache_dir,
    _safe_download_bytes,
    _validate_public_url,
)

# Minimal valid PNG / JPEG bytes
SAMPLE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
SAMPLE_JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
SAMPLE_WEBP = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 24


async def _mock_dns_resolver(host: str, port: int) -> List[str]:
    mapping: Dict[str, List[str]] = {
        "cdn.public.test": ["93.184.216.34"],
        "cdn2.public.test": ["93.184.216.35"],
        "img.baidu.test": ["220.181.38.148"],
        "upload.wikimedia.test": ["198.35.26.112"],
        "w.wallhaven.test": ["104.18.2.10"],
        "live.openverse.test": ["151.101.1.69"],
        "evil-loopback.test": ["127.0.0.1"],
        "evil-private.test": ["10.0.0.8"],
        "evil-metadata.test": ["169.254.169.254"],
        "evil-mixed.test": ["93.184.216.34", "192.168.1.5"],
        "evil-v6mapped.test": ["::ffff:127.0.0.1"],
    }
    if host not in mapping:
        raise OSError(f"unmocked host: {host}")
    return mapping[host]


class _CountingOversizedStream(httpx.AsyncByteStream):
    """Stream that yields 64 KiB chunks up to 20 chunks; verifies early abort."""

    def __init__(self, chunk_size: int = 65536, total_chunks: int = 20) -> None:
        self.chunk_size = chunk_size
        self.total_chunks = total_chunks
        self.yielded_chunks = 0

    async def __aiter__(self):
        for i in range(self.total_chunks):
            self.yielded_chunks += 1
            if i == 0:
                yield SAMPLE_PNG + b"\x00" * (self.chunk_size - len(SAMPLE_PNG))
            else:
                yield b"\x00" * self.chunk_size

    async def aclose(self) -> None:
        return None


def _make_api_mock_transport(captured_headers: List[Dict[str, str]] | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        host = request.url.host
        if captured_headers is not None:
            captured_headers.append({"url": url, "referer": request.headers.get("referer", "")})

        # 4 source search endpoints
        if host == "image.baidu.com" and request.url.path == "/":
            return httpx.Response(200, text="ok")
        if host == "image.baidu.com" and request.url.path == "/search/acjson":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "hoverURL": "https://evil-private.test/ssrf.png",
                            "fromPageTitleEnc": "SSRF 恶意图",
                            "width": 100,
                            "height": 100,
                        },
                        {
                            "hoverURL": "https://img.baidu.test/palace.jpg",
                            "fromPageTitleEnc": "故宫实拍",
                            "width": 1200,
                            "height": 800,
                        },
                    ]
                },
            )
        if host == "zh.wikipedia.org":
            return httpx.Response(
                200,
                json={
                    "query": {
                        "pages": {
                            "1": {
                                "title": "故宫博物院",
                                "thumbnail": {
                                    "source": "https://upload.wikimedia.test/gugong.png",
                                    "width": 1280,
                                    "height": 720,
                                },
                            }
                        }
                    }
                },
            )
        if host == "commons.wikimedia.org":
            return httpx.Response(
                200,
                json={
                    "query": {
                        "pages": {
                            "2": {
                                "title": "File:Cat.webp",
                                "imageinfo": [
                                    {
                                        "mime": "image/webp",
                                        "thumburl": "https://upload.wikimedia.test/cat.webp",
                                        "thumbwidth": 800,
                                        "thumbheight": 600,
                                    }
                                ],
                            }
                        }
                    }
                },
            )
        if host == "wallhaven.cc":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "path": "https://w.wallhaven.test/cybercat.png",
                            "resolution": "1920x1080",
                            "dimension_x": 1920,
                            "dimension_y": 1080,
                        }
                    ]
                },
            )
        if host == "api.openverse.org":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "Openverse Cat",
                            "url": "https://live.openverse.test/open_cat.jpg",
                            "width": 1024,
                            "height": 768,
                        }
                    ]
                },
            )

        # Public image CDN responses
        if url == "https://img.baidu.test/palace.jpg":
            return httpx.Response(200, content=SAMPLE_JPG)
        if url == "https://upload.wikimedia.test/gugong.png":
            return httpx.Response(200, content=SAMPLE_PNG)
        if url == "https://upload.wikimedia.test/cat.webp":
            return httpx.Response(200, content=SAMPLE_WEBP)
        if url == "https://w.wallhaven.test/cybercat.png":
            return httpx.Response(200, content=SAMPLE_PNG)
        if url == "https://live.openverse.test/open_cat.jpg":
            return httpx.Response(200, content=SAMPLE_JPG)
        if url == "https://cdn.public.test/big_valid.png":
            # Valid PNG exceeding MAX_PREVIEW_IMAGE_BYTES (4 MiB) but under MAX_IMAGE_BYTES (15 MiB)
            return httpx.Response(200, content=SAMPLE_PNG + b"\x00" * (MAX_PREVIEW_IMAGE_BYTES + 1024))
        if url == "https://cdn.public.test/redir_ok.png":
            return httpx.Response(302, headers={"Location": "https://cdn2.public.test/final.png"})
        if url == "https://cdn2.public.test/final.png":
            return httpx.Response(200, content=SAMPLE_PNG)
        if url == "https://cdn.public.test/redir_ssrf.png":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        if url == "https://cdn.public.test/loop1":
            return httpx.Response(302, headers={"Location": "https://cdn.public.test/loop2"})
        if url == "https://cdn.public.test/loop2":
            return httpx.Response(302, headers={"Location": "https://cdn.public.test/loop3"})
        if url == "https://cdn.public.test/loop3":
            return httpx.Response(302, headers={"Location": "https://cdn.public.test/loop4"})
        if url == "https://cdn.public.test/loop4":
            return httpx.Response(302, headers={"Location": "https://cdn.public.test/loop5"})
        if url == "https://cdn.public.test/cl_too_big.png":
            return httpx.Response(200, headers={"Content-Length": str(20 * 1024 * 1024)}, content=SAMPLE_PNG)
        if url == "https://cdn.public.test/not_image.html":
            return httpx.Response(200, content=b"<html><body>not an image</body></html>")
        return httpx.Response(404, text="not found")

    return httpx.MockTransport(handler)


class TestWebImageSearchOffline(unittest.IsolatedAsyncioTestCase):
    async def test_01_ssrf_public_ip_and_url_validation(self) -> None:
        # Public IPs allowed
        self.assertTrue(_is_public_ip("93.184.216.34"))
        self.assertTrue(_is_public_ip("2606:2800:220:1:248:1893:25c8:1946"))
        # Non-public IPs blocked
        for bad_ip in (
            "127.0.0.1",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "0.0.0.0",
            "::1",
            "fc00::1",
            "fe80::1",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
        ):
            self.assertFalse(_is_public_ip(bad_ip), f"Expected blocked IP: {bad_ip}")

        # Bad schemes / credentials / private DNS blocked
        for bad_url in (
            "file:///etc/passwd",
            "ftp://cdn.public.test/a.png",
            "https://user:pass@cdn.public.test/a.png",
            "http://127.0.0.1:6185/api",
            "http://169.254.169.254/latest/meta-data/",
            "https://evil-loopback.test/a.png",
            "https://evil-private.test/a.png",
            "https://evil-metadata.test/a.png",
            "https://evil-mixed.test/a.png",
            "https://evil-v6mapped.test/a.png",
        ):
            ok, reason = await _validate_public_url(bad_url, resolver=_mock_dns_resolver)
            self.assertFalse(ok, f"Expected blocked URL: {bad_url}")
            self.assertTrue(reason)

        ok, _ = await _validate_public_url("https://cdn.public.test/ok.png", resolver=_mock_dns_resolver)
        self.assertTrue(ok)

    async def test_02_redirect_ssrf_hop_limit_and_referer_strip(self) -> None:
        captured: List[Dict[str, str]] = []
        transport = _make_api_mock_transport(captured)
        async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
            # 1-hop valid public redirect succeeds and strips Referer across origins
            data, ext, mime, err = await _safe_download_bytes(
                client,
                "https://cdn.public.test/redir_ok.png",
                referer="https://origin.example/",
                resolver=_mock_dns_resolver,
            )
            self.assertIsNotNone(data, err)
            self.assertEqual(ext, ".png")
            self.assertEqual(mime, "image/png")
            self.assertEqual(captured[-2]["referer"], "https://origin.example/")
            self.assertEqual(captured[-1]["referer"], "")

            # 302 redirect to cloud metadata IP is blocked
            data2, _, _, err2 = await _safe_download_bytes(
                client,
                "https://cdn.public.test/redir_ssrf.png",
                resolver=_mock_dns_resolver,
            )
            self.assertIsNone(data2)
            self.assertIn("非公网", err2)

            # >3 hops blocked
            data3, _, _, err3 = await _safe_download_bytes(
                client,
                "https://cdn.public.test/loop1",
                resolver=_mock_dns_resolver,
            )
            self.assertIsNone(data3)
            self.assertIn("重定向超过", err3)

    async def test_03_streaming_size_cap_and_magic_bytes(self) -> None:
        stream = _CountingOversizedStream(chunk_size=65536, total_chunks=20)

        def stream_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/stream_big.png":
                return httpx.Response(200, stream=stream)
            return _make_api_mock_transport().handle_request(request)

        transport = httpx.MockTransport(stream_handler)
        async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
            # Content-Length pre-check rejects immediately
            data, _, _, err = await _safe_download_bytes(
                client,
                "https://cdn.public.test/cl_too_big.png",
                resolver=_mock_dns_resolver,
            )
            self.assertIsNone(data)
            self.assertIn("上限", err)

            # Stream without Content-Length aborts early at custom 256 KiB cap
            data2, _, _, err2 = await _safe_download_bytes(
                client,
                "https://cdn.public.test/stream_big.png",
                max_bytes=256 * 1024,
                resolver=_mock_dns_resolver,
            )
            self.assertIsNone(data2)
            self.assertIn("流式下载", err2)
            self.assertLess(stream.yielded_chunks, 10, "Should abort early without reading full stream")

            # Non-image magic bytes rejected
            data3, _, _, err3 = await _safe_download_bytes(
                client,
                "https://cdn.public.test/not_image.html",
                resolver=_mock_dns_resolver,
            )
            self.assertIsNone(data3)
            self.assertIn("非有效图片", err3)

    async def test_04_gate0a_preview_mode_returns_image_content_and_skips_ssrf(self) -> None:
        ctx = MagicMock()
        ctx.send_message = AsyncMock(return_value=True)
        ev = MagicMock()
        ev.unified_msg_origin = "qq_napcat:GroupMessage:100000"

        with tempfile.TemporaryDirectory() as td:
            plugin = WebImageSearchPlugin(ctx, {"cache_dir": td, "max_preview_images": 2})
            plugin._dns_resolver = _mock_dns_resolver
            plugin._http_transport = _make_api_mock_transport()

            res = await plugin.web_search_images(ev, query="故宫", source="auto", count=2, send_to_chat=False)
            self.assertIsInstance(res, CallToolResult)
            self.assertGreaterEqual(len(res.content), 2)
            self.assertIsInstance(res.content[0], TextContent)
            payload = json.loads(res.content[0].text)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["sent_count"], 0)
            self.assertEqual(payload["preview_count"], 2)
            self.assertIn("next_step_hint", payload)
            # SSRF candidate skipped; valid baidu + wikimedia returned
            urls = [r["url"] for r in payload["results"]]
            self.assertNotIn("https://evil-private.test/ssrf.png", urls)
            self.assertIn("https://img.baidu.test/palace.jpg", urls)
            self.assertIn("https://upload.wikimedia.test/gugong.png", urls)
            # Zero local_path exposure
            self.assertNotIn("local_path", res.content[0].text)
            self.assertNotIn(td, res.content[0].text)
            # ImageContent valid base64 & mimeType
            imgs = [c for c in res.content if isinstance(c, ImageContent)]
            self.assertEqual(len(imgs), 2)
            self.assertEqual(imgs[0].mimeType, "image/jpeg")
            self.assertEqual(base64.b64decode(imgs[0].data), SAMPLE_JPG)
            ctx.send_message.assert_not_awaited()

    async def test_05_gate0a_direct_send_mode_returns_lightweight_str_no_local_path(self) -> None:
        ctx = MagicMock()
        ctx.send_message = AsyncMock(return_value=True)
        ev = MagicMock()
        ev.unified_msg_origin = "qq_napcat:GroupMessage:100000"

        with tempfile.TemporaryDirectory() as td:
            plugin = WebImageSearchPlugin(ctx, {"cache_dir": td, "max_send_per_call": 1})
            plugin._dns_resolver = _mock_dns_resolver
            plugin._http_transport = _make_api_mock_transport()

            raw = await plugin.web_search_images(ev, query="故宫", source="auto", count=2, send_to_chat=True)
            # Must remain lightweight str JSON (no extra Vision Token)
            self.assertIsInstance(raw, str)
            self.assertNotIn("local_path", raw)
            self.assertNotIn(td, raw)
            payload = json.loads(raw)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["sent_count"], 1)
            self.assertEqual(ctx.send_message.await_count, 1)

    async def test_06_four_source_routing_and_empty_query(self) -> None:
        ctx = MagicMock()
        ev = MagicMock()
        ev.unified_msg_origin = "qq_napcat:GroupMessage:100000"

        with tempfile.TemporaryDirectory() as td:
            plugin = WebImageSearchPlugin(ctx, {"cache_dir": td, "max_preview_images": 0})
            plugin._dns_resolver = _mock_dns_resolver
            plugin._http_transport = _make_api_mock_transport()

            # Empty query
            empty = json.loads(await plugin.web_search_images(ev, query="   "))
            self.assertFalse(empty["ok"])

            # English auto routes openverse + wallhaven + wikimedia
            en_raw = await plugin.web_search_images(ev, query="cyberpunk cat", source="auto", count=3, send_to_chat=False)
            self.assertIsInstance(en_raw, str)  # max_preview_images=0 degrades to pure text JSON
            en_payload = json.loads(en_raw)
            self.assertTrue(en_payload["ok"])
            sources = {r["source"] for r in en_payload["results"]}
            self.assertEqual(sources, {"openverse", "wallhaven", "wikimedia"})

            # Explicit wallhaven
            wh_raw = await plugin.web_search_images(ev, query="cyberpunk cat", source="wallhaven", count=1, send_to_chat=False)
            wh_payload = json.loads(wh_raw)
            self.assertEqual(wh_payload["results"][0]["source"], "wallhaven")

    async def test_07_oversized_preview_image_skips_base64_but_keeps_metadata(self) -> None:
        def big_handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "wallhaven.cc":
                return httpx.Response(
                    200,
                    json={"data": [{"path": "https://cdn.public.test/big_valid.png", "resolution": "4000x3000"}]},
                )
            return _make_api_mock_transport().handle_request(request)

        ctx = MagicMock()
        ev = MagicMock()
        ev.unified_msg_origin = "qq_napcat:GroupMessage:100000"

        with tempfile.TemporaryDirectory() as td:
            plugin = WebImageSearchPlugin(ctx, {"cache_dir": td, "max_preview_images": 3})
            plugin._dns_resolver = _mock_dns_resolver
            plugin._http_transport = httpx.MockTransport(big_handler)

            raw = await plugin.web_search_images(ev, query="huge", source="wallhaven", count=1, send_to_chat=False)
            # Exceeds 4 MiB preview cap -> degrades to str JSON without Vision OOM
            self.assertIsInstance(raw, str)
            payload = json.loads(raw)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["preview_count"], 0)
            self.assertFalse(payload["results"][0]["preview_attached"])

    def test_08_cache_dir_fallback_and_windows_permission_error_prune(self) -> None:
        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            # 1. Explicit config wins
            self.assertEqual(_resolve_cache_dir({"cache_dir": td1}), Path(td1))
            # 2. Env fallback
            with patch.dict(os.environ, {ENV_CACHE_DIR: td2}):
                self.assertEqual(_resolve_cache_dir({}), Path(td2))
            # 3. StarTools fallback
            with patch.dict(os.environ, {ENV_CACHE_DIR: ""}), patch(
                "astrbot_plugin_web_image_search.main.StarTools.get_data_dir",
                return_value=td1,
            ):
                self.assertEqual(_resolve_cache_dir({}), Path(td1) / "cache")

            # _prune_cache tolerates Windows PermissionError on a locked file
            ctx = MagicMock()
            plugin = WebImageSearchPlugin(ctx, {"cache_dir": td1})
            files = []
            for idx in range(5):
                fp = Path(td1) / f"webimg_{idx}.png"
                fp.write_bytes(SAMPLE_PNG)
                os.utime(fp, (1000 + idx, 1000 + idx))
                files.append(fp)

            locked_name = "webimg_1.png"
            orig_unlink = Path.unlink

            def flaky_unlink(self_path: Path, missing_ok: bool = False) -> None:
                if self_path.name == locked_name:
                    raise PermissionError("file locked by another process")
                orig_unlink(self_path, missing_ok=missing_ok)

            with patch.object(Path, "unlink", flaky_unlink):
                plugin._prune_cache(keep=2)

            # Oldest file webimg_0.png must still be pruned even though webimg_1.png raised PermissionError
            self.assertFalse((Path(td1) / "webimg_0.png").exists())
            self.assertTrue((Path(td1) / "webimg_1.png").exists())
            self.assertTrue((Path(td1) / "webimg_4.png").exists())

    def test_09_ast_logger_and_sanitization_audit(self) -> None:
        for f in PLUGIN_DIR.glob("*.py"):
            if f.name.startswith("test_"):
                continue
            src = f.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"[A-Za-z]:[/\\][^\"'\s]*web_image_cache", src))
            tree = ast.parse(src, filename=str(f))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
                    self.fail(f"Forbidden print() in {f.name}:{node.lineno}")
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name in ("logging", "loguru"):
                            self.fail(f"Forbidden import {alias.name} in {f.name}:{node.lineno}")

        # Ensure schema & test have no hardcoded personal host path or 10-digit real QQ/group IDs
        schema_txt = (PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"[A-Za-z]:[/\\][^\"'\s]*web_image_cache", schema_txt))
        test_txt = Path(__file__).read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"GroupMessage:\d{7,}", test_txt))


if __name__ == "__main__":
    unittest.main()
