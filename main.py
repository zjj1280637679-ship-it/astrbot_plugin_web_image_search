# -*- coding: utf-8 -*-
"""
astrbot_plugin_web_image_search — 多源零 Key 网络搜图插件
=======================================================
专为联网搜索子代理 (`web_fact_checker`) 设计的客观搜图工具：
- 整合 4 个零 Key 高可用图源：
  1. baidu     (百度图片 JSON API — 中文全网/人物/梗图/生活首选)
  2. wikimedia (中文维基百科 + Wikimedia Commons — 百科/历史/地标/科普高清原图)
  3. wallhaven (Wallhaven API v1 purity=100 — 高清插画/二次元/壁纸)
  4. openverse (Openverse CC API v1 — 全球实景摄影与艺术图)
- 逐跳 DNS/IP 公网校验防 SSRF + 流式 15 MiB 硬上限 + 魔数验图；
- Gate 0A 双模式：send_to_chat=False 返回多模态 ImageContent 视觉预览，
  send_to_chat=True 保留一步直发自由（零额外 Vision Token）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import os
import re
import socket
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import httpx
import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools, register
from mcp.types import CallToolResult, ImageContent, TextContent

PLUGIN_NAME = "astrbot_plugin_web_image_search"
ENV_CACHE_DIR = "ASTRBOT_WEB_IMAGE_CACHE_DIR"
MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_PREVIEW_IMAGE_BYTES = 4 * 1024 * 1024
STREAM_CHUNK_BYTES = 65536
MAX_REDIRECTS = 3
REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
WIKI_UA = "AstrBotWebImageSearch/1.1 (https://github.com/AstrBotDevs/AstrBot)"

EXT_TO_MIME: Dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

DnsResolver = Callable[[str, int], Awaitable[List[str]]]


def _has_cjk(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


def _detect_ext(data: bytes) -> str:
    if len(data) < 12:
        return ""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ""


def _detect_ext_and_mime(data: bytes) -> Tuple[str, str]:
    ext = _detect_ext(data)
    if not ext:
        return "", ""
    return ext, EXT_TO_MIME.get(ext, "")


def _is_public_ip(ip_str: str) -> bool:
    raw = str(ip_str or "").strip().split("%", 1)[0]
    if not raw:
        return False
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_global) and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


async def _default_dns_resolver(host: str, port: int) -> List[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips: List[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0]).split("%", 1)[0]
        if ip_str and ip_str not in seen:
            seen.add(ip_str)
            ips.append(ip_str)
    return ips


async def _validate_public_url(
    url: str,
    resolver: Optional[DnsResolver] = None,
) -> Tuple[bool, str]:
    raw = str(url or "").strip()
    if not raw:
        return False, "空 URL"
    try:
        parsed = urlsplit(raw)
    except Exception:
        return False, "非法 URL"

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, f"禁止的协议: {scheme or 'unknown'}"
    if parsed.username is not None or parsed.password is not None:
        return False, "禁止含凭据的 URL"

    host = (parsed.hostname or "").strip()
    if not host:
        return False, "缺少主机名"

    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return False, "非法端口"

    # IP 字面量直接判定
    bare_host = host.split("%", 1)[0]
    try:
        ipaddress.ip_address(bare_host)
        if not _is_public_ip(bare_host):
            return False, "拦截非公网 IP 地址"
        return True, ""
    except ValueError:
        pass

    resolve_fn = resolver or _default_dns_resolver
    try:
        ips = await resolve_fn(host, port)
    except Exception:
        return False, "DNS 解析失败"

    if not ips:
        return False, "DNS 无有效解析记录"

    for ip_str in ips:
        if not _is_public_ip(ip_str):
            return False, "拦截解析至非公网地址的目标"
    return True, ""


def _url_origin(url: str) -> Tuple[str, str, int]:
    parsed = urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        port = 0
    return scheme, host, port


async def _safe_download_bytes(
    client: httpx.AsyncClient,
    url: str,
    referer: str = "",
    *,
    max_bytes: int = MAX_IMAGE_BYTES,
    max_redirects: int = MAX_REDIRECTS,
    resolver: Optional[DnsResolver] = None,
) -> Tuple[Optional[bytes], str, str, str]:
    cur_url = str(url or "").strip()
    cur_referer = str(referer or "").strip()

    for hop in range(max_redirects + 1):
        ok, reason = await _validate_public_url(cur_url, resolver=resolver)
        if not ok:
            return None, "", "", reason

        _, host, _ = _url_origin(cur_url)
        ua = WIKI_UA if ("wikimedia" in host or "wikipedia" in host) else BROWSER_UA
        headers: Dict[str, str] = {"User-Agent": ua}
        if cur_referer:
            headers["Referer"] = cur_referer

        try:
            async with client.stream(
                "GET",
                cur_url,
                headers=headers,
                follow_redirects=False,
            ) as resp:
                if resp.status_code in REDIRECT_STATUS_CODES:
                    if hop >= max_redirects:
                        return None, "", "", f"重定向超过 {max_redirects} 跳上限"
                    loc = str(resp.headers.get("location") or "").strip()
                    if not loc:
                        return None, "", "", "重定向缺少 Location 头"
                    next_url = urljoin(cur_url, loc)
                    if _url_origin(next_url) != _url_origin(cur_url):
                        cur_referer = ""
                    cur_url = next_url
                    continue

                if resp.status_code != 200:
                    return None, "", "", f"HTTP {resp.status_code}"

                cl_raw = str(resp.headers.get("content-length") or "").strip()
                if cl_raw:
                    try:
                        if int(cl_raw) > max_bytes:
                            return None, "", "", f"响应头声明超过 {max_bytes // (1024 * 1024)}MB 上限"
                    except ValueError:
                        pass

                buf = bytearray()
                async for chunk in resp.aiter_bytes(STREAM_CHUNK_BYTES):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        return None, "", "", f"流式下载超过 {max_bytes // (1024 * 1024)}MB 上限"

                if not buf:
                    return None, "", "", "空文件"
                data = bytes(buf)
                ext, mime = _detect_ext_and_mime(data)
                if not ext or not mime:
                    return None, "", "", "返回非有效图片格式"
                return data, ext, mime, ""
        except Exception as exc:
            return None, "", "", str(exc)[:120]

    return None, "", "", f"重定向超过 {max_redirects} 跳上限"


def _resolve_cache_dir(config: Dict[str, Any]) -> Path:
    cfg_dir = str(config.get("cache_dir") or "").strip()
    if cfg_dir:
        return Path(cfg_dir)
    env_dir = str(os.environ.get(ENV_CACHE_DIR) or "").strip()
    if env_dir:
        return Path(env_dir)
    try:
        return Path(StarTools.get_data_dir(PLUGIN_NAME)) / "cache"
    except Exception:
        return Path(__file__).resolve().parent / "data" / "cache"


async def _search_baidu(client: httpx.AsyncClient, query: str, limit: int) -> List[Dict[str, Any]]:
    try:
        await client.get("https://image.baidu.com/", headers={"User-Agent": BROWSER_UA})
        resp = await client.get(
            "https://image.baidu.com/search/acjson",
            params={
                "tn": "resultjson_com",
                "ipn": "rj",
                "fp": "result",
                "word": query,
                "pn": 0,
                "rn": max(8, limit * 3),
            },
            headers={
                "User-Agent": BROWSER_UA,
                "Referer": "https://image.baidu.com/",
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        if resp.status_code != 200 or not resp.text:
            return []
        items: List[Dict[str, Any]] = []
        seen: set[str] = set()
        try:
            data = resp.json().get("data") or []
        except Exception:
            data = []
        for row in data:
            if not isinstance(row, dict):
                continue
            url = str(row.get("hoverURL") or row.get("middleURL") or row.get("thumbURL") or "").strip()
            if not url.startswith(("http://", "https://")) or url in seen:
                continue
            seen.add(url)
            title = re.sub(r"<[^>]+>", "", str(row.get("fromPageTitleEnc") or row.get("fromPageTitle") or query)).strip()
            items.append(
                {
                    "source": "baidu",
                    "title": title[:80],
                    "url": url,
                    "referer": "https://image.baidu.com/",
                    "width": int(row.get("width") or 0),
                    "height": int(row.get("height") or 0),
                }
            )
            if len(items) >= limit:
                break
        if not items:
            for u in re.findall(r'"thumbURL":"(https?://[^"]+)"', resp.text):
                if u in seen:
                    continue
                seen.add(u)
                items.append(
                    {
                        "source": "baidu",
                        "title": query,
                        "url": u,
                        "referer": "https://image.baidu.com/",
                        "width": 0,
                        "height": 0,
                    }
                )
                if len(items) >= limit:
                    break
        return items
    except Exception as exc:
        logger.debug(f"[{PLUGIN_NAME}] baidu search failed: {exc}")
        return []


async def _search_wikimedia(client: httpx.AsyncClient, query: str, limit: int) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    seen: set[str] = set()
    try:
        if _has_cjk(query):
            r_wp = await client.get(
                "https://zh.wikipedia.org/w/api.php",
                params={
                    "action": "query",
                    "generator": "search",
                    "gsrsearch": query,
                    "gsrlimit": max(5, limit * 2),
                    "prop": "pageimages",
                    "piprop": "original|thumbnail",
                    "pithumbsize": 1280,
                    "format": "json",
                },
                headers={"User-Agent": WIKI_UA},
            )
            if r_wp.status_code == 200:
                pages = (r_wp.json().get("query") or {}).get("pages") or {}
                for page in pages.values():
                    img = page.get("thumbnail") or page.get("original") or {}
                    url = str(img.get("source") or "").strip()
                    if not url or url in seen or url.lower().endswith(".svg"):
                        continue
                    seen.add(url)
                    items.append(
                        {
                            "source": "wikimedia",
                            "title": str(page.get("title") or query)[:80],
                            "url": url,
                            "referer": "https://zh.wikipedia.org/",
                            "width": int(img.get("width") or 0),
                            "height": int(img.get("height") or 0),
                        }
                    )
                    if len(items) >= limit:
                        return items

        r_cm = await client.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "generator": "search",
                "gsrnamespace": 6,
                "gsrsearch": query,
                "gsrlimit": max(5, limit * 2),
                "prop": "imageinfo",
                "iiprop": "url|size|mime",
                "iiurlwidth": 1280,
                "format": "json",
            },
            headers={"User-Agent": WIKI_UA},
        )
        if r_cm.status_code == 200:
            pages = (r_cm.json().get("query") or {}).get("pages") or {}
            for page in pages.values():
                infos = page.get("imageinfo") or []
                if not infos:
                    continue
                info = infos[0]
                mime = str(info.get("mime") or "")
                if not mime.startswith("image/") or "svg" in mime:
                    continue
                url = str(info.get("thumburl") or info.get("url") or "").strip()
                if not url or url in seen:
                    continue
                seen.add(url)
                items.append(
                    {
                        "source": "wikimedia",
                        "title": str(page.get("title") or query).replace("File:", "")[:80],
                        "url": url,
                        "referer": "https://commons.wikimedia.org/",
                        "width": int(info.get("thumbwidth") or info.get("width") or 0),
                        "height": int(info.get("thumbheight") or info.get("height") or 0),
                    }
                )
                if len(items) >= limit:
                    break
    except Exception as exc:
        logger.debug(f"[{PLUGIN_NAME}] wikimedia search failed: {exc}")
    return items


async def _search_wallhaven(client: httpx.AsyncClient, query: str, limit: int) -> List[Dict[str, Any]]:
    try:
        resp = await client.get(
            "https://wallhaven.cc/api/v1/search",
            params={"q": query, "purity": "100", "sorting": "relevance"},
            headers={"User-Agent": WIKI_UA},
        )
        if resp.status_code != 200:
            return []
        rows = resp.json().get("data") or []
        items: List[Dict[str, Any]] = []
        for row in rows[:limit]:
            url = str(row.get("path") or "").strip()
            if not url:
                continue
            items.append(
                {
                    "source": "wallhaven",
                    "title": f"{query} ({row.get('resolution', '')})".strip(),
                    "url": url,
                    "referer": "https://wallhaven.cc/",
                    "width": int(row.get("dimension_x") or 0),
                    "height": int(row.get("dimension_y") or 0),
                }
            )
        return items
    except Exception as exc:
        logger.debug(f"[{PLUGIN_NAME}] wallhaven search failed: {exc}")
        return []


async def _search_openverse(client: httpx.AsyncClient, query: str, limit: int) -> List[Dict[str, Any]]:
    try:
        resp = await client.get(
            "https://api.openverse.org/v1/images/",
            params={"q": query, "page_size": max(5, limit * 2)},
            headers={"User-Agent": WIKI_UA},
        )
        if resp.status_code != 200:
            return []
        rows = resp.json().get("results") or []
        items: List[Dict[str, Any]] = []
        for row in rows:
            url = str(row.get("url") or "").strip()
            if not url or url.lower().endswith(".svg"):
                continue
            items.append(
                {
                    "source": "openverse",
                    "title": str(row.get("title") or query)[:80],
                    "url": url,
                    "referer": "",
                    "width": int(row.get("width") or 0),
                    "height": int(row.get("height") or 0),
                }
            )
            if len(items) >= limit:
                break
        return items
    except Exception as exc:
        logger.debug(f"[{PLUGIN_NAME}] openverse search failed: {exc}")
        return []


@register(
    PLUGIN_NAME,
    "zjj1280637679-ship-it",
    "零 Key 多源网络搜图插件（百度图片 / Wikimedia / Wallhaven / Openverse），专为联网搜索子代理设计",
    "1.1.0",
)
class WebImageSearchPlugin(Star):
    def __init__(self, context: Context, config: Optional[AstrBotConfig] = None) -> None:
        super().__init__(context, config)
        self.config = config or {}
        self.cache_dir = _resolve_cache_dir(self.config)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.max_send = max(1, min(int(self.config.get("max_send_per_call") or 3), 5))
        raw_preview = self.config.get("max_preview_images")
        self.max_preview = max(0, min(int(3 if raw_preview is None else raw_preview), 5))
        self.timeout_s = max(5, min(int(self.config.get("request_timeout_s") or 12), 30))
        self._dns_resolver: Optional[DnsResolver] = None
        self._http_transport: Optional[httpx.AsyncBaseTransport] = None

    def _build_client(self) -> httpx.AsyncClient:
        kwargs: Dict[str, Any] = {
            "follow_redirects": False,
            "timeout": self.timeout_s,
        }
        if self._http_transport is not None:
            kwargs["transport"] = self._http_transport
        return httpx.AsyncClient(**kwargs)

    def _prune_cache(self, keep: int = 80) -> None:
        entries: List[Tuple[float, Path]] = []
        try:
            candidates = list(self.cache_dir.glob("*.*"))
        except OSError:
            return
        for p in candidates:
            try:
                entries.append((p.stat().st_mtime, p))
            except OSError:
                continue
        entries.sort(key=lambda item: item[0], reverse=True)
        for _, old in entries[keep:]:
            try:
                old.unlink(missing_ok=True)
            except OSError:
                continue

    async def _download_to_cache(
        self, client: httpx.AsyncClient, url: str, referer: str = ""
    ) -> Tuple[Optional[Path], str, str, int]:
        data, ext, mime, err = await _safe_download_bytes(
            client,
            url,
            referer,
            max_bytes=MAX_IMAGE_BYTES,
            max_redirects=MAX_REDIRECTS,
            resolver=self._dns_resolver,
        )
        if data is None:
            return None, "", err, 0
        digest = hashlib.sha256(data).hexdigest()[:20]
        fp = self.cache_dir / f"webimg_{digest}{ext}"
        try:
            await asyncio.to_thread(fp.write_bytes, data)
            await asyncio.to_thread(self._prune_cache)
        except OSError as exc:
            return None, "", str(exc)[:120], 0
        return fp, mime, "", len(data)

    @filter.llm_tool(name="web_search_images")
    async def web_search_images(
        self,
        event: AstrMessageEvent,
        query: str,
        source: str = "auto",
        count: int = 3,
        send_to_chat: bool = False,
    ) -> Any:
        """多源网络搜图工具（百度图片 / Wikimedia 百科原图 / Wallhaven 壁纸插画 / Openverse 摄影），支持安全防盗链验图、先看后选视觉预览与按需一步直发 QQ。

        Args:
            query(string): 搜图关键词（中文搜日常/人物/梗图/地标推荐直接用中文；搜壁纸/二次元插画/全球摄影可加英文关键词）。
            source(string): 图源策略："auto"=自动优选多源互补（默认）；"baidu"=百度图片；"wikimedia"=百科高清原图；"wallhaven"=高清壁纸插画；"openverse"=全球摄影。
            count(number): 返回/发送的图片数量（1~5，默认 3）。
            send_to_chat(boolean): 是否直接把搜到且验图通过的图片发送到当前聊天室（默认 False，返回视觉预览供核验水印/内容；当用户明确要找图直发群聊/私聊时传 True 一步直发）。
        """
        q = str(query or "").strip()
        if not q:
            return json.dumps({"ok": False, "error": "query 不能为空"}, ensure_ascii=False)

        want = max(1, min(int(count or 3), 5))
        src = str(source or "auto").strip().lower()

        async with self._build_client() as client:
            if src == "baidu":
                tasks = [_search_baidu(client, q, want + 2)]
            elif src == "wikimedia":
                tasks = [_search_wikimedia(client, q, want + 2)]
            elif src == "wallhaven":
                tasks = [_search_wallhaven(client, q, want + 2)]
            elif src == "openverse":
                tasks = [_search_openverse(client, q, want + 2)]
            else:
                if _has_cjk(q):
                    tasks = [
                        _search_baidu(client, q, want + 2),
                        _search_wikimedia(client, q, max(2, want)),
                    ]
                else:
                    tasks = [
                        _search_openverse(client, q, want + 1),
                        _search_wallhaven(client, q, want + 1),
                        _search_wikimedia(client, q, max(2, want)),
                    ]

            batches = await asyncio.gather(*tasks, return_exceptions=True)
            merged: List[Dict[str, Any]] = []
            seen_urls: set[str] = set()
            for b in batches:
                if not isinstance(b, list):
                    continue
                for item in b:
                    u = item.get("url", "")
                    if u and u not in seen_urls:
                        seen_urls.add(u)
                        merged.append(item)

            if not merged:
                return json.dumps(
                    {"ok": False, "query": q, "error": "各图源未搜到匹配图片，请换更简短或英文关键词重试。"},
                    ensure_ascii=False,
                )

            results: List[Dict[str, Any]] = []
            image_contents: List[ImageContent] = []
            sent_count = 0
            send_cap = min(want, self.max_send)
            preview_cap = min(want, self.max_preview)
            sid = str(getattr(event, "unified_msg_origin", "") or "").strip()

            if send_to_chat:
                for cand in merged:
                    if len(results) >= want:
                        break
                    if sent_count < send_cap:
                        fp, mime, err, size_bytes = await self._download_to_cache(
                            client, cand["url"], cand.get("referer", "")
                        )
                        if fp is None:
                            continue
                        try:
                            if sid and hasattr(self.context, "send_message"):
                                await self.context.send_message(
                                    sid, MessageChain([Comp.Image.fromFileSystem(str(fp))])
                                )
                            elif hasattr(event, "send"):
                                await event.send(
                                    MessageChain([Comp.Image.fromFileSystem(str(fp))])
                                )
                            sent_count += 1
                            results.append(
                                {
                                    "source": cand["source"],
                                    "title": cand["title"],
                                    "url": cand["url"],
                                    "mime": mime,
                                    "bytes": size_bytes,
                                    "sent_to_chat": True,
                                }
                            )
                        except Exception as exc:
                            logger.warning(f"[{PLUGIN_NAME}] 发送图片到 QQ 失败: {exc}")
                            results.append(
                                {
                                    "source": cand["source"],
                                    "title": cand["title"],
                                    "url": cand["url"],
                                    "sent_to_chat": False,
                                    "error": str(exc)[:100],
                                }
                            )
                    else:
                        results.append(
                            {
                                "source": cand["source"],
                                "title": cand["title"],
                                "url": cand["url"],
                                "width": cand.get("width", 0),
                                "height": cand.get("height", 0),
                                "sent_to_chat": False,
                            }
                        )

                return json.dumps(
                    {
                        "ok": len(results) > 0,
                        "query": q,
                        "source_mode": src,
                        "sent_count": sent_count,
                        "results": results,
                    },
                    ensure_ascii=False,
                )

            # send_to_chat=False: 安全下载验图并返回视觉预览 (Gate 0A)
            for cand in merged:
                if len(results) >= want:
                    break
                data, _, mime, err = await _safe_download_bytes(
                    client,
                    cand["url"],
                    cand.get("referer", ""),
                    max_bytes=MAX_IMAGE_BYTES,
                    max_redirects=MAX_REDIRECTS,
                    resolver=self._dns_resolver,
                )
                if data is None:
                    continue
                attach_preview = (
                    len(image_contents) < preview_cap
                    and len(data) <= MAX_PREVIEW_IMAGE_BYTES
                )
                if attach_preview:
                    b64 = base64.b64encode(data).decode("ascii")
                    image_contents.append(
                        ImageContent(type="image", data=b64, mimeType=mime)
                    )
                results.append(
                    {
                        "index": len(results) + 1,
                        "source": cand["source"],
                        "title": cand["title"],
                        "url": cand["url"],
                        "width": cand.get("width", 0),
                        "height": cand.get("height", 0),
                        "mime": mime,
                        "bytes": len(data),
                        "preview_attached": attach_preview,
                        "sent_to_chat": False,
                    }
                )

        payload_obj: Dict[str, Any] = {
            "ok": len(results) > 0,
            "query": q,
            "source_mode": src,
            "sent_count": 0,
            "preview_count": len(image_contents),
            "results": results,
        }
        if image_contents:
            payload_obj["next_step_hint"] = (
                "已附带候选图视觉预览，请核验画面无水印/无广告且与主题一致后，"
                "再决定直接引用说明，或以 send_to_chat=True 一步发送给用户。"
            )
            payload_json = json.dumps(payload_obj, ensure_ascii=False)
            return CallToolResult(
                content=[
                    TextContent(type="text", text=payload_json),
                    *image_contents,
                ]
            )
        if not results:
            payload_obj["error"] = "候选图均未通过安全校验或下载失败，请更换关键词重试。"
        return json.dumps(payload_obj, ensure_ascii=False)
