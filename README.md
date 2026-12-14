<div align="center">

<img src="./logo.png" width="116" height="116" alt="全网淘图 Logo" />

# 🖼️ 全网淘图 (`astrbot_plugin_web_image_search`)

**零 API Key 聚合 4 大免费高可用图源 · 逐跳防 SSRF 验图 · 先看后选与一步直发双模式兼得**

[![Version](https://img.shields.io/badge/version-v1.1.0-3b82f6?style=flat-square)](#)
[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.0.0-10b981?style=flat-square)](https://github.com/AstrBotDevs/AstrBot)
[![LLM Tools](https://img.shields.io/badge/LLM%20Tools-1%20单入口-f59e0b?style=flat-square)](#核心工作流)
[![Security](https://img.shields.io/badge/Security-SSRF%20%2B%2015MiB%20Stream-ef4444?style=flat-square)](#安全边界与防线)

</div>

---

## ✨ 为什么要做「全网淘图」？

当你在 QQ 群里让 AI “找一张故宫雪景高清图”或“搜几张赛博朋克猫猫壁纸”时，传统的纯链接搜图往往会翻车：
1. **付费门槛高**：动辄需要 Google Custom Search / Bing / SerpAPI 密钥，额度用完直接罢工；
2. **防盗链秒裂图**：直接把外网图片链接发给 QQ，十有八九变成一张“此图片来自第三方网站”的防盗链裂图；
3. **盲选踩水印坑**：AI 只看得到一串干巴巴的 URL，根本看不见画面内容，常常把带满屏水印的广告图当成宝发出来；
4. **安全隐患大**：无校验跟随第三方 302 重定向、整包拉取未知大图，容易触发内网 SSRF 或瞬间撑爆内存。

**全网淘图 v1.1** 把 4 个零 Key 高可用图源压缩成 **1 个精简工具 `web_search_images`**，自带防盗链真图校验与逐跳 SSRF 护盾，并同时提供 **“先看后选视觉预览”** 与 **“一步直发省 Token”** 两种自由切换的路径！

---

## 🔄 核心工作流

```mermaid
flowchart LR
    Q["🔍 query + source"] --> R{"语言 / 图源路由"}
    R -- "中文 auto" --> B["百度图片 + Wikimedia"]
    R -- "英文 auto" --> G["Openverse + Wallhaven + Wikimedia"]
    R -- "指定单源" --> S["baidu / wikimedia / wallhaven / openverse"]
    B & G & S --> D["🛡️ 逐跳公网 IP 校验 (≤3 跳)<br/>+ 64KiB 流式 15MiB 硬顶 + 魔数验图"]
    D --> M{"send_to_chat?"}
    M -- "False (默认 · 先看后选)" --> V["👁️ CallToolResult(ImageContent)<br/>≤4MiB 视觉预览 · 剔除水印/广告"]
    M -- "True (一步直发)" --> C["🚀 落盘缓存 → 直发 QQ<br/>返回轻量 JSON (零 Vision Token)"]
```

### 传统搜图方式 vs 全网淘图 v1.1

| 维度 | 传统纯链接搜图 | 🖼️ 全网淘图 v1.1 |
|---|---|---|
| **API 成本** | 需要付费 Search API Key | **0 Key 开箱即用**（百度 / Wikimedia / Wallhaven / Openverse） |
| **防裂图能力** | 直接发外链，极易被防盗链拦截 | **真图魔数校验 + 本地缓存落地**，发往 QQ 100% 可显 |
| **画面核验（Gate 0A）** | 模型只能盲猜 URL 标题 | `send_to_chat=False` 直接返回 **多模态 `ImageContent`** 亲眼看图选优 |
| **直发效率（Gate 0A）** | 要么盲发、要么强拆两轮对话 | `send_to_chat=True` **保留一步直发自由**，零额外 Vision Token |
| **下载安全** | `follow_redirects=True` + 全量内存读取 | **逐跳 DNS/IP 公网校验 + 15 MiB 流式硬上限**，零宿主机路径暴露 |

---

## 🎯 4 大图源与场景速查

| `source` | 对应图源 | 擅长场景 |
|---|---|---|
| `auto`（默认） | 中文走 `baidu + wikimedia`；英文走 `openverse + wallhaven + wikimedia` | 日常大多数搜图需求，自动互补 |
| `baidu` | 百度图片 JSON 接口 | 中文人物、新闻配图、梗图、生活实拍 |
| `wikimedia` | 中文维基百科 + Wikimedia Commons | 百科词条、历史文物、地标建筑、科普高清原图 |
| `wallhaven` | Wallhaven API v1 (`purity=100` 全年龄) | 高清二次元插画、桌面壁纸、赛博/风景原画 |
| `openverse` | Openverse CC API v1 | 全球知识共享摄影作品与艺术图 |

---

## ⚙️ 配置项速查

| 配置项 | 说明 | 默认值 |
|---|---|---|
| `max_send_per_call` | 单次 `send_to_chat=True` 最多直发张数（1~5），防止刷屏 | `3` |
| `max_preview_images` | `send_to_chat=False` 最多附带视觉预览图数（0~5；设 `0` 退回纯文本） | `3` |
| `request_timeout_s` | 单次搜图与验图下载超时上限（5~30 秒） | `12` |
| `cache_dir` | 可选自定义缓存目录；留空自动按 `ASTRBOT_WEB_IMAGE_CACHE_DIR` → AstrBot 插件数据目录解析 | `""` |

---

## 🛡️ 安全边界与防线

- **逐跳 SSRF 拦截**：禁用自动重定向，最多手动跟踪 3 跳；每一跳全量校验 DNS 解析出的 A/AAAA（含 IPv4-mapped IPv6），严格拦截回环、私网、链路本地与云元数据（`169.254.169.254`），同时放行一切合法公网图片 CDN；跨源跳转自动剥离 `Referer`。
- **流式防 OOM & 防 Vision 撑爆**：下载阶段按 `64 KiB` 分块累加，硬顶 `15 MiB`；预览模式单图超过 `4 MiB` 自动跳过 base64 编码仅保留元数据。
- **零宿主机路径暴露**：返回给模型的 JSON 彻底移除 `local_path`，缓存清理采用异步线程池且容忍 Windows 文件占用 `PermissionError`。

> 📘 完整架构契约、安全不变量与 ADR 决策记录请参阅工程技术规范：[TECH_SPEC.md](./TECH_SPEC.md)。
