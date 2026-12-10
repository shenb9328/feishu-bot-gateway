# Feishu Bot Gateway (`mybot` & Web Clipper)

基于飞书官方 WebSocket 长连接（无需公网 IP 回调）的全能智能体网关，集成了 **mybot 命理/格式转换/网页提取菜单栏机器人** 与 **24 小时临时公网分享服务 (`web-clipper`)**。

本文档面向开发者与 AI Agent 编写，完整说明了系统架构、状态机逻辑、依赖清单与新机器从零部署流程。

---

## 1. 系统架构与核心文件

```text
飞书客户端 (mybot 菜单栏 / 文件上传 / 链接消息)
        │  WebSocket (lark-oapi)
        ▼
bot_gateway.py  ──┬──► mingli CLI (命理排盘) + latest_paipan.json (会话级排盘缓存)
                  ├──► md_to_docx.py (Markdown -> Word 排版引擎，支持加目录/无目录)
                  ├──► pdf_tools.py (LibreOffice Word->PDF + Ghostscript/PyMuPDF 平衡压缩)
                  ├──► session_manager.py (多会话上下文与独立案件/材料目录隔离)
                  └──► web-clipper/server.py (127.0.0.1:8768)
                         ├── AI 对话提取 (ChatGPT/Gemini/DeepSeek/Claude/Grok -> .md / .txt)
                         ├── 微信网页提取 (公众号/朋友圈 -> .md / .txt / 平衡压缩图文 .pdf)
                         └── 24 小时临时公网下载服务 (/clip/raw, /clip/docx, /clip/pdf)
```

| 文件路径 | 职责说明 |
| :--- | :--- |
| `bot_gateway.py` | 飞书 WebSocket 网关主程序，包含 `mybot` 8 大菜单指令、文件/链接双输入路由、会话管理与卡片回调 |
| `pdf_tools.py` | Word 转 PDF（LibreOffice 无头独立 Profile）与 PDF 平衡算法压缩（Ghostscript `/ebook` + PyMuPDF 兜底） |
| `md_to_docx.py` | Markdown 转 Word (`.docx`) 排版引擎，支持封面、自动目录（可选）、标题/表格/公式规范 |
| `card_builder.py` | 飞书交互式卡片构建器（上传进度卡片、MD 转 Word 模式选择卡片等） |
| `session_manager.py` | 会话隔离管理器，为每个私聊/话题群维护独立上下文与 `materials/` 目录 |
| `web-clipper/server.py` | 本机 HTTP 提取与 24h 临时文件分享服务（默认监听 `127.0.0.1:8768`） |
| `web-clipper/ai_exporter_parser.py` | ChatGPT / Gemini / Claude / Grok / DeepSeek 对话 DOM 解析器 |
| `install.sh` | Ubuntu/Debian 新机器一键安装脚本（系统包 + 微软雅黑字体 + Python 依赖） |
| `requirements.txt` | Python 依赖清单 |

---

## 2. `mybot` 菜单栏功能与状态机逻辑

飞书开放平台为 `mybot` 配置自定义菜单栏，所有菜单项均采用 **「发送消息」** 触发方式，精准匹配以下 8 条消息：

### 2.1 初始化
- **触发消息**：`初始化`
- **执行逻辑**：
  1. 调用 `session_mgr.reset_conversation(session_key, status="idle")` 清空 LLM 上下文与会话材料记录。
  2. 清空 `PENDING_MD_CONVERSIONS[session_key]`（待转 Word 的 MD 队列）。
  3. 清空 `MYBOT_PENDING_MODE[session_key]`（当前待输入模式状态机）。
  4. 清空 `MYBOT_LAST_GENERATED_DOCX[session_key]`（上次 `md转word` 生成的 Word 记录）。
  5. 清除 `latest_paipan.json` 中当前会话（`session_key` / `parent_chat_id`）的排盘缓存。

### 2.2 命理 / 子菜单
1. **排盘**（触发消息：`排盘`）
   - 调用 `cmd_paipan()` 执行本机 `mingli -f markdown` 排盘程序。
   - 将排盘结果写入 `latest_paipan.json`（按 `session_key` 隔离），并立即回复排盘结果。
   - 同时支持自由文本排盘指令（如 `排盘 北京 明天上午10点`）。
2. **解读**（触发消息：`解读`）
   - 仅检查当前会话在 `latest_paipan.json` 中是否存在排盘缓存。
   - **若无排盘记录**（例如刚点过 `初始化` 或从未排盘）：直接提示用户“尚未检测到排盘结果，请先点击【排盘】”，**不调用 LLM**。
   - **若有排盘记录**：将最近一次排盘结果注入提示词，调用 LLM（`execute_agent_task`）输出专业命理解读。

### 2.3 格式 / 子菜单（支持独立文件上传 + 文件链接双输入）
所有格式转换均支持 **上传本地文件** 或 **发送 HTTP(S) 文件直链**（例如 `web-clipper` 生成的 `.md`/`.docx`/`.pdf` 链接）：

1. **md转word**（触发消息：`md转word`）
   - 设置 `MYBOT_PENDING_MODE[session_key] = "md_to_word"`。
   - 收到 `.md`/`.markdown` 文件或链接后，弹出飞书交互卡片（或回复 `1`/`2`）选择 **「加目录」** 或 **「不加目录」**，调用 `md_to_docx.convert_markdown_to_docx()` 生成 `.docx` 并返回 24 小时下载链接。
   - **自动衔接**：生成的 `.docx` 会自动写入 `MYBOT_LAST_GENERATED_DOCX[session_key]` 与 `pending_files`。
2. **word转pdf**（触发消息：`word转pdf`）
   - **优先级 1（无缝衔接）**：若存在 `MYBOT_LAST_GENERATED_DOCX[session_key]`（刚执行过 `md转word`），直接将该 `.docx` 作为输入，立即转为 PDF 并按平衡算法压缩。
   - **优先级 2**：若当前会话刚上传过 `.docx`/`.doc` 文件，直接转换最近一份。
   - **优先级 3**：设置 `MYBOT_PENDING_MODE[session_key] = "word_to_pdf"`，等待用户上传 `.docx`/`.doc` 文件或发送 Word 文件链接；收到后跳过繁重的 OCR 预解析，直接走 `pdf_tools.convert_word_to_pdf(..., compress=True)` 并返回下载链接与体积对比。
3. **pdf压缩**（触发消息：`pdf压缩`）
   - 若当前会话刚上传过 `.pdf` 文件，直接对最近一份执行平衡算法压缩。
   - 否则设置 `MYBOT_PENDING_MODE[session_key] = "pdf_compress"`，等待用户上传 `.pdf` 文件或发送 PDF 链接；收到后跳过 OCR 预解析，直接调用 `pdf_tools.compress_pdf_balanced()` 返回压缩后下载链接与压缩率统计。

### 2.4 网页提取 / 子菜单
1. **AI对话提取**（触发消息：`AI对话提取`）
   - 设置 `MYBOT_PENDING_MODE[session_key] = "ai_clip"`。
   - 收到 ChatGPT / Gemini / DeepSeek / Claude / Grok 分享链接后，调用 `web-clipper` (`POST http://127.0.0.1:8768/clip/api/fetch`) 提取完整对话，返回 **Markdown (`.md`)** 与 **纯文本 (`.txt`)** 链接。
2. **微信网页提取**（触发消息：`微信网页提取`）
   - 设置 `MYBOT_PENDING_MODE[session_key] = "wechat_clip"`。
   - 收到微信公众号/朋友圈链接后，调用 `web-clipper` 提取全文与图片，生成 **Markdown (`.md`)**、**纯文本 (`.txt`)**，并通过 Chromium 渲染图文 PDF 后自动调用 `pdf_tools.compress_pdf_balanced()` 进行平衡压缩，一并返回三个链接。

### 2.5 直链自动识别规则（免点菜单）
当用户未主动切换模式、直接发送 URL 时：
- 若 URL 路径以 `.md` / `.markdown` / `.docx` / `.doc` / `.pdf` 结尾：`handle_file_url_for_mybot()` 自动下载文件到会话隔离目录并按扩展名触发对应流程（`.md` 弹加目录选择卡片、`.docx/.doc` 自动转 PDF 并压缩、`.pdf` 自动平衡压缩）。
- 其他网页链接：自动走 `handle_web_clip()` 网页提取。

---

## 3. PDF 平衡算法压缩原理 (`pdf_tools.py`)

平衡算法目标：**保留 100% 矢量文字、字体子集与排版清晰度，仅对高分辨率图片与冗余流进行智能压缩**。

1. **主引擎：Ghostscript `/ebook` 平衡档**
   - 彩色/灰度图：Bicubic 下采样至 **150 DPI**
   - 单色图：Subsample 下采样至 **300 DPI**
   - 开启 `-dDetectDuplicateImages=true`、`-dCompressFonts=true`、`-dSubsetFonts=true`、`-dAutoRotatePages=/None`
2. **兜底引擎：PyMuPDF (`fitz`) + Pillow**
   - 当 Ghostscript 不可用或压缩率不足 5% 时，自动尝试 PyMuPDF 逐图重采样（长边上限 `1600px`、JPEG `quality=75`，跳过 `<25KB` 的小图标/印章）+ `garbage=4, deflate=True, clean=True`，取更小者。
3. **防膨胀保护**：若压缩后体积 ≥ 原体积的 98%，则原样保留原文件，绝不反向变大。

---

## 4. 依赖清单

### 系统级依赖 (Ubuntu / Debian)
- `python3`, `python3-pip`, `curl`, `fontconfig`
- `libreoffice-writer`（Word 转 PDF 核心引擎）
- `ghostscript`（PDF 平衡压缩核心引擎）
- `poppler-utils`（`pdftoppm` 等 PDF 辅助工具）
- **中文字体**：`fonts-noto-cjk`、`fonts-wqy-zenhei`、**微软雅黑 (`Microsoft YaHei` Regular + Bold)**（确保 Word 转 PDF 中文字体与换行和 Windows 一致）
- **浏览器**（`web-clipper` 渲染微信 PDF 与 AI 对话页）：`chromium` / `google-chrome`

### Python 依赖 (`requirements.txt`)
- `lark-oapi>=1.3.0`
- `requests>=2.31.0`
- `python-docx>=1.1.0`
- `PyMuPDF>=1.24.0`
- `Pillow>=10.0.0`
- `pypdf>=4.0.0`
- `beautifulsoup4>=4.12.0`
- `playwright>=1.44.0`

---

## 5. 新机器从零安装与运行指南

### 第一步：克隆仓库并一键安装依赖
```bash
git clone git@github.com:shenb9328/feishu-bot-gateway.git
cd feishu-bot-gateway
chmod +x install.sh
./install.sh
```
`install.sh` 会自动安装 `libreoffice-writer`、`ghostscript`、`fonts-noto-cjk`、**微软雅黑（常规+粗体）** 以及全部 Python 依赖，并生成 `config.json`。

### 第二步：填写飞书应用凭证
编辑 `config.json`：
```json
{
  "app_id": "cli_xxxxxxxxxxxx",
  "app_secret": "xxxxxxxxxxxxxxxxxxxxxxxx",
  "default_project_dir": "/path/to/workspace",
  "default_model": "gemini-3.8-flash-medium",
  "projects_root": "/path/to/workspace",
  "allowed_open_ids": [],
  "engine": "myai"
}
```

### 第三步：飞书开放平台配置（`mybot`）
1. **事件订阅**：选择「使用长连接接收事件」，订阅 `im.message.receive_v1` 与卡片回调 `card.action.trigger`。
2. **机器人自定义菜单**：按以下结构配置，所有按钮动作均设为 **「发送消息」**，发送内容与菜单名一致：
   - `初始化`
   - `命理` → 子菜单：`排盘`、`解读`
   - `格式` → 子菜单：`md转word`、`word转pdf`、`pdf压缩`
   - `网页提取` → 子菜单：`AI对话提取`、`微信网页提取`

### 第四步：启动服务（手动或 Systemd 常驻）

**手动调试启动**：
```bash
# 终端 1：启动 Web Clipper（默认监听 127.0.0.1:8768）
python3 web-clipper/server.py

# 终端 2：启动 mybot 网关
python3 -u bot_gateway.py --config config.json
```

**Systemd 常驻部署**：
参考仓库内的 `feishu-agent.service` / `feishu-agent@.service` 模板配置 systemd 用户级或系统级服务，启动并设为开机自启：
```bash
systemctl --user daemon-reload
systemctl --user enable --now feishu-agent.service
```
