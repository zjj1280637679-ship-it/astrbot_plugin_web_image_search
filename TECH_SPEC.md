# Technical Specification: `astrbot_plugin_web_image_search`

- **插件标识**：`astrbot_plugin_web_image_search`（全网淘图）
- **版本**：`1.1.0`
- **定位**：专为联网搜索子代理（如 `web_fact_checker`，运行于具备 Vision 能力的模型且仅挂载检索类工具）设计的零 Key 多源网络搜图与安全验图插件。

---

## 1. 架构边界与系统定位

本插件对外仅注册 **1 个单入口 LLM 工具** `web_search_images`，内部解耦为三层：

1. **多源检索路由层**（`_search_baidu` / `_search_wikimedia` / `_search_wallhaven` / `_search_openverse`）
   - 仅访问 4 组固定官方 HTTPS 检索接口，不依赖付费 API Key。
   - `source="auto"` 按关键词语言特征自动编排：含 CJK 字符走 `baidu + wikimedia`；非 CJK 走 `openverse + wallhaven + wikimedia`。
   - 并发 `asyncio.gather(..., return_exceptions=True)`，按 URL 去重合并候选列表。
2. **安全下载与验图层**（`_validate_public_url` + `_safe_download_bytes` + `_detect_ext_and_mime`）
   - 面向不可信第三方图床 URL 执行逐跳公网 IP 校验、流式字节硬上限与二进制魔数识别。
3. **Gate 0A 双模态出口层**
   - `send_to_chat=False`（默认 · 先看后选）：返回 `mcp.types.CallToolResult([TextContent(json), ImageContent...])`，把验图通过的候选图直接送入模型 Vision 上下文核验水印/广告，由 AstrBot Core `tool_image_cache` 接管底层缓存路径。
   - `send_to_chat=True`（一步直发自由）：下载落盘到插件缓存目录并通过 `context.send_message` / `event.send` 直发当前会话，返回轻量纯文本 JSON（零额外 Vision Token 开销）。

---

## 2. 接口契约与数据流

### 2.1 LLM 工具签名

```python
web_search_images(
    query: str,
    source: str = "auto",      # "auto" | "baidu" | "wikimedia" | "wallhaven" | "openverse"
    count: int = 3,            # clamp [1, 5]
    send_to_chat: bool = False,
) -> str | CallToolResult
```

### 2.2 返回契约

- **`send_to_chat=False` 且至少 1 张图满足预览条件（`len(data) <= 4 MiB` 且 `max_preview_images > 0`）**：
  - 返回 `CallToolResult(content=[TextContent(type="text", text=json_str), ImageContent(type="image", data=base64_str, mimeType=mime), ...])`。
  - `TextContent` JSON 字段：`ok`、`query`、`source_mode`、`sent_count`（`0`）、`preview_count`、`next_step_hint`、`results[]`。
  - `results[]` 单项字段：`index`、`source`、`title`、`url`、`width`、`height`、`mime`、`bytes`、`preview_attached`、`sent_to_chat`。**严禁包含 `local_path` 等宿主机路径字段。**
  - 与 `web_fact_checker` 实证对齐：生产中 `web_fact_checker` 运行于 `gemini-3-flash-preview`（支持 Vision），工具白名单为 `["web_search_deepseek", "deepseek_fetch_web_page", "web_search_images"]`（未挂载 `send_message_to_user`），因此 `next_step_hint` 引导模型核验画面后选择文字引用或调用 `send_to_chat=True` 发送。
- **`send_to_chat=False` 但 `max_preview_images=0` 或全部合规图均超过 `4 MiB` 预览阈值 / 全部校验失败**：
  - 优雅降级为纯文本 JSON `str`，不抛未捕获异常、不触发 Vision OOM。
- **`send_to_chat=True`（一步直发模式）**：
  - 返回轻量纯文本 JSON `str`（`ok`、`query`、`source_mode`、`sent_count`、`results[]`），单次直发上限为 `min(count, max_send_per_call)`；不含 `local_path`，不附带 `ImageContent`。

---

## 3. 安全不变量与失败语义

| 不变量 | 强制机制 | 失败语义 |
|---|---|---|
| **禁止 SSRF（含 302 跳转内网）** | 禁用 `follow_redirects=True`；手动最多 `MAX_REDIRECTS=3` 跳；每跳均经 `_validate_public_url` 检查协议（仅 `http/https`）、拒绝凭据 URL，并对 IP 字面量或 `getaddrinfo` 全量 A/AAAA（含 `ipv4_mapped` 拆包）执行 `ip.is_global` 且非 `private/loopback/link_local/multicast/reserved/unspecified` 校验（拦截 `127/8`、`10/8`、`172.16/12`、`192.168/16`、`169.254.169.254`、`100.64/10`、`::1`、`fc00::/7`、`fe80::/10`、`::ffff:127.0.0.1`）。跨源重定向时自动清空 `Referer`。 | 单张候选静默跳过并顺延下一候选；全部跳过则返回 `ok: false`。 |
| **防大响应 OOM** | `client.stream("GET", ...)` 先验 `Content-Length > 15 MiB` 秒拒；再按 `64 KiB` 分块累加，累计超过 `MAX_IMAGE_BYTES = 15 MiB` 立即中止迭代并丢弃。 | 单张跳过，绝不读爆内存。 |
| **防 Vision OOM** | `send_to_chat=False` 模式下，仅对前 `min(count, max_preview_images)` 张且单图 `<= 4 MiB`（`MAX_PREVIEW_IMAGE_BYTES`）的真图进行 base64 编码。 | 超 4 MiB 的合法图片仍保留文本元数据（`preview_attached: false`）。 |
| **真实图片魔数校验** | `_detect_ext_and_mime` 校验 PNG / JPEG / GIF / WEBP 魔数头，拒绝 HTML、SVG、防盗链错误页与空字节。 | 单张跳过，杜绝发裂图。 |
| **零宿主机路径暴露** | 返回给 LLM 的所有 JSON 均移除 `local_path`；`cache_dir` 取消硬编码宿主机路径，按 `config["cache_dir"] -> env(ASTRBOT_WEB_IMAGE_CACHE_DIR) -> StarTools.get_data_dir(PLUGIN_NAME)/cache` 回退。 | 模型上下文不可观测宿主机磁盘拓扑。 |
| **Windows 缓存清理容错** | `_prune_cache` 通过 `asyncio.to_thread` 异步执行，对每个文件的 `stat()` 与 `unlink(missing_ok=True)` 单独捕获 `OSError`（含 Windows `PermissionError`）。 | 单个被占用文件跳过，不阻塞也不中断剩余旧缓存清理。 |

---

## 4. 配置项与运行时约束

| 配置项 | 类型 | 默认值 | 约束与说明 |
|---|---|---|---|
| `max_send_per_call` | `int` | `3` | `[1, 5]`，单次 `send_to_chat=True` 最多直发张数，防群聊刷屏。 |
| `max_preview_images` | `int` | `3` | `[0, 5]`，`send_to_chat=False` 最多附带 `ImageContent` 张数；设为 `0` 时纯文本返回。 |
| `request_timeout_s` | `int` | `12` | `[5, 30]`，单次 HTTP 检索与下载超时（秒）。 |
| `cache_dir` | `string` | `""` | 可选自定义缓存目录；留空按 `ASTRBOT_WEB_IMAGE_CACHE_DIR` → `StarTools.get_data_dir` 自动解析。 |

---

## 5. Patch vs Mechanism ADR（Gate 0B 可逆性判定）

1. **ADR-1（机制级改造）**：以“手动逐跳公网 IP 校验 + 流式 64 KiB 分块硬限流”替代 `httpx.AsyncClient(follow_redirects=True)` 与整包 `resp.content`。
   - *理由*：全量读入 + 自动跳转属于架构级安全漏洞类别（SSRF + OOM），无法靠事后黑名单补丁根治；新下载器以纯异步函数封装并暴露 `resolver` 与 `_http_transport` 注入点，兼具安全根治与 100% 离线可测性。
2. **ADR-2（机制级改造 · Gate 0A 消极自由补偿）**：`send_to_chat=False` 升级为 `CallToolResult(TextContent + ImageContent)`，同时**完整保留 `send_to_chat=True` 一步直发自由**并返回轻量 `str` JSON。
   - *理由*：避免两类范畴错误——既消除子代理“盲选 URL 易中水印/广告”的缺陷，又拒绝把所有搜图强拆为两轮 Vision 调用而剥夺一步直发的低延迟与低 Token 自由。
3. **ADR-3（精准补丁）**：缓存目录三级回退去硬编码、移除返回 JSON 中 `local_path`、`_prune_cache` 单文件 `OSError` 容错与线程池异步化。
   - *理由*：保持对存量用户显式配置 `cache_dir` 100% 向后兼容，改动局部且可逆。
4. **ADR-4（边界权衡）**：对图片下载采用“放行一切合法公网 IP、拦截所有非公网地址”策略，而不采用静态域名白名单。
   - *理由*：Baidu / Openverse 等聚合图源指向全球长尾图片 CDN，域名白名单会大面积误杀合法图片；同时记录请求前 `getaddrinfo` 全记录校验的边界（面向常规 302/内网/云元数据 SSRF 拦截率 100%，极端毫秒级 DNS Rebinding 由宿主出口隔离兜底）。

---

## 6. 测试矩阵与验收清单

- **离线单测套件**：`test_web_image_search.py`（9 项独立测试，基于 `httpx.MockTransport` + 可注入假 `resolver` + `TemporaryDirectory`，零外网、零真实 QQ/群号、零宿主机硬编码路径）：
  1. 公网 IP 放行与全类非公网 IP / 非法协议 / 凭据 URL / 混合解析拦截；
  2. 合法跨源 302 放行且剥离 `Referer`、302 跳云元数据 `169.254.169.254` 拦截、超 3 跳拦截；
  3. `Content-Length` 超限秒拒、无头分块流超限提前中断、非图片魔数拦截；
  4. Gate 0A `send_to_chat=False` 返回 `CallToolResult(ImageContent)`、跳过 SSRF 候选补位、零 `local_path`；
  5. Gate 0A `send_to_chat=True` 一步直发且返回轻量 `str` JSON（零 `ImageContent`、零 `local_path`）；
  6. 4 源中英文自动路由与显式单源指定、空 query 拒绝、`max_preview_images=0` 降级；
  7. 单图超 `4 MiB` 预览阈值跳过 base64 编码防 Vision OOM；
  8. `cache_dir` 三级回退与 `_prune_cache` 遇到 `PermissionError` 继续清理其余旧文件；
  9. AST 禁止 `print()` / `logging` / `loguru` 审计 + 源码与测试脱敏正则审计。
- **验收标准**：AstrBot venv `python -B test_web_image_search.py -v` 连续双跑 9/9 PASS，通过 `:6185` 单插件热重载验证 0 ERROR / 0 WARN。
