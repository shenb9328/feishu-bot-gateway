#!/usr/bin/env python3
"""
AI 对话解析与 Markdown 渲染引擎（借鉴 AI Exporter v4.6.6 核心算法）
- 统一中间表示（IR）：Message(role, model, contents[], created_at)
- 平台专属解析：ChatGPT（mapping 树线性化 / DOM 角色兜底）、Gemini（角色容器 + DOM→MD）、
  DeepSeek（API → IR）、Claude / Grok（角色容器 + DOM→MD）
- 自研轻量 Turndown（HTML → GFM Markdown）：保留代码块围栏、表格、列表、LaTeX 公式、图片，剥离 UI 噪声
"""

import datetime
import json
import re
import urllib.parse
from bs4 import BeautifulSoup, NavigableString, Tag


# ---------------------------------------------------------------------------
# 1. 平台识别
# ---------------------------------------------------------------------------

def detect_ai_platform(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path.lower()
    if host in ("chatgpt.com", "chat.openai.com") and ("/share/" in path or "/s/" in path):
        return "chatgpt"
    if host in ("gemini.google.com", "share.gemini.google"):
        return "gemini"
    if host == "chat.deepseek.com" and "/share/" in path:
        return "deepseek"
    if host == "claude.ai":
        return "claude"
    if host == "grok.com":
        return "grok"
    return ""


# ---------------------------------------------------------------------------
# 2. 时间戳归一化（对标 AI Exporter su / normalizeCreatedAtForApi）
# ---------------------------------------------------------------------------

def format_timestamp(ts) -> str:
    if ts is None or ts == "":
        return ""
    if isinstance(ts, str):
        s = ts.strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}", s):
            return s.replace("T", " ")[:19]
        try:
            ts = float(s)
        except Exception:
            return ""
    if isinstance(ts, (int, float)) and ts > 0:
        if ts > 1e12:
            ts = ts / 1000.0
        try:
            tz = datetime.timezone(datetime.timedelta(hours=8))
            return datetime.datetime.fromtimestamp(ts, tz=tz).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return ""
    return ""


# ---------------------------------------------------------------------------
# 3. 轻量 HTML -> GFM Markdown 转换器（对标 Turndown + KaTeX LaTeX 提取）
# ---------------------------------------------------------------------------

_NOISE_SELECTORS = [
    "script", "style", "noscript", "svg", "button", "mat-icon",
    "[role='button']", "[aria-hidden='true']",
    "[jsaction*='aimRenderComplete:']",
    ".copy-button", ".code-block-decoration", ".feedback-buttons",
    ".response-footer", ".action-bar", ".tts-button",
]


def _extract_code_lang(pre_tag: Tag, code_tag: Tag | None) -> str:
    for el in (code_tag, pre_tag):
        if not el:
            continue
        for cls in el.get("class") or []:
            m = re.match(r"^(?:language|lang)-([a-zA-Z0-9_+#.-]+)$", str(cls))
            if m:
                return m.group(1)
        data_lang = el.get("data-lang") or el.get("data-language")
        if data_lang:
            return str(data_lang).strip()
    # Gemini 代码块常见结构：header 里有语言名
    prev = pre_tag.find_previous_sibling()
    if prev and isinstance(prev, Tag):
        txt = prev.get_text(" ", strip=True)
        if txt and len(txt) <= 20 and re.match(r"^[a-zA-Z0-9_+#.-]+$", txt):
            return txt.lower()
    return ""


def _extract_katex_tex(el: Tag) -> str:
    """从 KaTeX / MathML 节点提取原始 LaTeX，避免重复渲染文本"""
    ann = el.find("annotation", attrs={"encoding": "application/x-tex"})
    if ann and ann.get_text(strip=True):
        return ann.get_text(strip=True)
    data_math = el.get("data-math") or el.get("data-tex")
    if data_math:
        return str(data_math).strip()
    return ""


def _render_table(table: Tag) -> str:
    rows = []
    for tr in table.find_all("tr"):
        cells = []
        for cell in tr.find_all(["th", "td"], recursive=False):
            cell_md = _node_to_md(cell, in_table=True).strip()
            cell_md = re.sub(r"\s*\n+\s*", " ", cell_md).replace("|", "\\|")
            cells.append(cell_md)
        if cells:
            rows.append(cells)
    if not rows:
        return ""
    col_count = max(len(r) for r in rows)
    norm_rows = [r + [""] * (col_count - len(r)) for r in rows]
    header = "| " + " | ".join(norm_rows[0]) + " |"
    sep = "| " + " | ".join(["---"] * col_count) + " |"
    body = ["| " + " | ".join(r) + " |" for r in norm_rows[1:]]
    return "\n\n" + "\n".join([header, sep] + body) + "\n\n"


def _node_to_md(node, list_depth: int = 0, in_table: bool = False) -> str:
    if isinstance(node, NavigableString):
        text = str(node)
        # 折叠多余空白但保留单词间空格
        text = re.sub(r"[ \t\r\n]+", " ", text)
        return text

    if not isinstance(node, Tag):
        return ""

    name = node.name.lower()
    if name in ("script", "style", "noscript", "svg", "button", "mat-icon", "nav", "footer", "header"):
        return ""

    # KaTeX / MathML 优先还原 LaTeX
    classes = set(str(c) for c in (node.get("class") or []))
    if name == "math" or "katex" in classes or "katex-display" in classes or node.get("data-math"):
        tex = _extract_katex_tex(node)
        if tex:
            is_display = (
                "katex-display" in classes
                or node.get("display") == "block"
                or (name == "div" and "math" in " ".join(classes))
            )
            return f"\n\n$$\n{tex}\n$$\n\n" if is_display else f"${tex}$"

    if name == "br":
        return " " if in_table else "\n"

    if name == "hr":
        return "\n\n---\n\n"

    if name == "pre":
        code_tag = node.find("code")
        lang = _extract_code_lang(node, code_tag)
        code_text = (code_tag or node).get_text("")
        code_text = code_text.strip("\n")
        fence = "````" if "```" in code_text else "```"
        return f"\n\n{fence}{lang}\n{code_text}\n{fence}\n\n"

    if name == "code":
        # 行内代码（非 pre 子节点）
        txt = node.get_text("")
        if "\n" in txt:
            return f"\n\n```\n{txt.strip()}\n```\n\n"
        tick = "``" if "`" in txt else "`"
        return f"{tick}{txt}{tick}"

    if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
        level = int(name[1])
        # 对话正文内标题降级到至少 ###，避免和 ## 提问 / ## 回复 冲突
        md_level = min(6, max(3, level + 1))
        inner = "".join(_node_to_md(c, list_depth, in_table) for c in node.children).strip()
        if not inner:
            return ""
        return f"\n\n{'#' * md_level} {inner}\n\n"

    if name in ("strong", "b"):
        inner = "".join(_node_to_md(c, list_depth, in_table) for c in node.children).strip()
        return f"**{inner}**" if inner else ""

    if name in ("em", "i"):
        inner = "".join(_node_to_md(c, list_depth, in_table) for c in node.children).strip()
        return f"*{inner}*" if inner else ""

    if name in ("del", "s", "strike"):
        inner = "".join(_node_to_md(c, list_depth, in_table) for c in node.children).strip()
        return f"~~{inner}~~" if inner else ""

    if name == "a":
        href = (node.get("href") or "").strip()
        inner = "".join(_node_to_md(c, list_depth, in_table) for c in node.children).strip()
        if not inner:
            return ""
        if href and href.startswith(("http://", "https://")):
            return f"[{inner}]({href})"
        return inner

    if name == "img":
        src = (node.get("src") or "").strip()
        alt = (node.get("alt") or "image").strip()
        if src and not src.startswith("data:image/svg"):
            return f"![{alt}]({src})"
        return ""

    if name == "blockquote":
        inner = "".join(_node_to_md(c, list_depth, in_table) for c in node.children).strip()
        if not inner:
            return ""
        quoted = "\n".join(f"> {line}" if line.strip() else ">" for line in inner.splitlines())
        return f"\n\n{quoted}\n\n"

    if name == "table":
        return _render_table(node)

    if name in ("ul", "ol"):
        items = []
        idx = 1
        for li in node.find_all("li", recursive=False):
            inner = "".join(_node_to_md(c, list_depth + 1, in_table) for c in li.children).strip()
            inner = re.sub(r"\n{3,}", "\n\n", inner)
            if not inner:
                continue
            indent = "  " * list_depth
            prefix = f"{idx}. " if name == "ol" else "- "
            lines = inner.splitlines()
            first = f"{indent}{prefix}{lines[0]}"
            rest = [f"{indent}  {ln}" if ln.strip() else "" for ln in lines[1:]]
            items.append("\n".join([first] + rest))
            idx += 1
        if not items:
            return ""
        return ("\n" if list_depth > 0 else "\n\n") + "\n".join(items) + ("\n" if list_depth > 0 else "\n\n")

    if name in ("p", "div", "section", "article"):
        inner = "".join(_node_to_md(c, list_depth, in_table) for c in node.children).strip()
        if not inner:
            return ""
        if in_table:
            return inner
        return f"\n\n{inner}\n\n"

    return "".join(_node_to_md(c, list_depth, in_table) for c in node.children)


def html_to_markdown(container: Tag) -> str:
    """将 DOM 容器清洗后转换为规范 GFM Markdown"""
    # 克隆避免破坏原 soup
    frag = BeautifulSoup(str(container), "html.parser")
    for sel in _NOISE_SELECTORS:
        try:
            for tag in frag.select(sel):
                tag.decompose()
        except Exception:
            pass
    md = _node_to_md(frag)
    # 清理多余空行与行尾空格
    md = re.sub(r"[ \t]+\n", "\n", md)
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md.strip()


# ---------------------------------------------------------------------------
# 4. 统一 Markdown 渲染器（对标 AI Exporter OC）
# ---------------------------------------------------------------------------

def render_ir_to_markdown(
    messages: list[dict],
    url: str,
    method: str,
    include_thinking: bool = True,
) -> str:
    """将统一 IR 消息列表渲染为规范 Markdown"""
    blocks = []
    for msg in messages:
        role = msg.get("role", "assistant")
        model = msg.get("model") or "AI"
        created_at = msg.get("created_at") or ""
        contents = msg.get("contents") or []

        header = "## 提问" if role == "user" else f"## {model} 回复"
        lines = [header]
        if created_at and role == "user":
            lines.append(f"\n*时间：{created_at}*")

        part_strs = []
        for blk in contents:
            btype = blk.get("type", "text")
            if btype == "thinking":
                think = (blk.get("content") or "").strip()
                if think and include_thinking:
                    part_strs.append(
                        f"<details>\n<summary>思考过程 (Thinking)</summary>\n\n{think}\n\n</details>"
                    )
            elif btype == "image":
                img_url = (blk.get("imageUrl") or "").strip()
                alt = (blk.get("alt") or "image").strip()
                if img_url:
                    part_strs.append(f"![{alt}]({img_url})")
            else:
                txt = (blk.get("content") or "").strip()
                if txt:
                    part_strs.append(txt)

        if not part_strs:
            continue

        lines.append("\n\n" + "\n\n".join(part_strs))
        blocks.append("".join(lines))

    if not blocks:
        return ""

    return (
        f"- **原始链接**：{url}\n"
        f"- **抓取方式**：{method}\n\n---\n\n"
        + "\n\n---\n\n".join(blocks)
    )


# ---------------------------------------------------------------------------
# 5. ChatGPT 分享页解析（mapping 树线性化 -> DOM 角色容器 -> 正则兜底）
# ---------------------------------------------------------------------------

def _clean_chatgpt_text(text: str) -> str:
    # 清理 ChatGPT 内部引用占位符（如 \ue200cite\ue202...\ue201）
    text = re.sub(r"\ue200.*?\ue201", "", text)
    return text.strip()


def _linearize_chatgpt_mapping(mapping: dict) -> list[dict]:
    """对标 AI Exporter Tle/kN：从 mapping 树中找最新叶节点并回溯成线性对话"""
    if not isinstance(mapping, dict) or not mapping:
        return []

    # 找叶节点（无 children 或 children 为空）
    leaves = []
    for node_id, node in mapping.items():
        if not isinstance(node, dict):
            continue
        children = node.get("children") or []
        if not children:
            msg = node.get("message") or {}
            ct = msg.get("create_time") or 0
            leaves.append((ct, node_id))

    if not leaves:
        return []
    leaves.sort(key=lambda x: x[0])
    leaf_id = leaves[-1][1]

    # 回溯到根
    path = []
    visited = set()
    cur = leaf_id
    while cur and cur not in visited and cur in mapping:
        visited.add(cur)
        path.append(mapping[cur])
        cur = mapping[cur].get("parent")
    path.reverse()

    messages = []
    for node in path:
        msg = node.get("message")
        if not isinstance(msg, dict):
            continue
        author = (msg.get("author") or {}).get("role") or ""
        if author not in ("user", "assistant"):
            continue
        meta = msg.get("metadata") or {}
        if meta.get("is_visually_hidden_from_conversation"):
            continue
        content = msg.get("content") or {}
        parts = content.get("parts") or []
        texts = []
        for p in parts:
            if isinstance(p, str):
                cleaned = _clean_chatgpt_text(p)
                if cleaned:
                    texts.append(cleaned)
            elif isinstance(p, dict) and p.get("text"):
                cleaned = _clean_chatgpt_text(str(p["text"]))
                if cleaned:
                    texts.append(cleaned)
        if not texts:
            continue
        messages.append({
            "role": author,
            "model": "ChatGPT",
            "contents": [{"type": "text", "content": "\n\n".join(texts)}],
            "created_at": format_timestamp(msg.get("create_time")),
        })
    return messages


def parse_chatgpt_share_html(html_text: str, url: str) -> tuple[str, list[dict], str]:
    """返回 (title, ir_messages, sub_method)"""
    soup = BeautifulSoup(html_text, "html.parser")
    title_el = soup.find("title")
    title = title_el.get_text(" ", strip=True) if title_el else "ChatGPT 分享对话"
    title = re.sub(r"\s*[-|]\s*ChatGPT\s*$", "", title, flags=re.I).strip() or "ChatGPT 分享对话"

    # 路径 1：尝试从 __NEXT_DATA__ 或内嵌 JSON 提取 mapping 树
    next_data = soup.find("script", id="__NEXT_DATA__")
    if next_data and next_data.string:
        try:
            nd = json.loads(next_data.string)
            sr = (
                nd.get("props", {})
                .get("pageProps", {})
                .get("serverResponse", {})
                .get("data", {})
            )
            if isinstance(sr, dict) and sr.get("mapping"):
                if sr.get("title"):
                    title = str(sr["title"]).strip()
                msgs = _linearize_chatgpt_mapping(sr["mapping"])
                if msgs:
                    return title, msgs, "Headless Chromium (ChatGPT Mapping 树)"
        except Exception:
            pass

    # 路径 2：从已渲染 DOM 的角色容器 [data-message-author-role] 提取（完整保留角色与 Markdown）
    role_nodes = soup.select("[data-message-author-role]")
    if role_nodes:
        msgs = []
        for node in role_nodes:
            role = (node.get("data-message-author-role") or "").lower()
            if role not in ("user", "assistant"):
                continue
            # 优先取 .markdown 正文容器
            md_container = node.select_one(".markdown, .whitespace-pre-wrap") or node
            md_text = _clean_chatgpt_text(html_to_markdown(md_container))
            if md_text:
                msgs.append({
                    "role": role,
                    "model": "ChatGPT",
                    "contents": [{"type": "text", "content": md_text}],
                    "created_at": "",
                })
        if msgs:
            return title, msgs, "Headless Chromium (ChatGPT DOM 角色解析)"

    # 路径 3：兜底匹配 React Router / SSR 内嵌 ["content",["string","..."]]
    matches = re.findall(r'\["content",\["string",("(?:\\.|[^"\\])*")\]\]', html_text)
    msgs = []
    seen = set()
    for idx, raw_str in enumerate(matches):
        try:
            text = _clean_chatgpt_text(json.loads(raw_str))
        except Exception:
            continue
        if not text or text in seen:
            continue
        seen.add(text)
        msgs.append({
            "role": "user" if idx % 2 == 0 else "assistant",
            "model": "ChatGPT",
            "contents": [{"type": "text", "content": text}],
            "created_at": "",
        })
    if msgs:
        return title, msgs, "Headless Chromium (ChatGPT SSR 兜底)"

    return title, [], ""


# ---------------------------------------------------------------------------
# 6. Gemini 分享页解析（角色容器 + Turndown DOM→MD，对标 AI Exporter mP）
# ---------------------------------------------------------------------------

def parse_gemini_share_html(html_text: str, url: str) -> tuple[str, list[dict], str]:
    soup = BeautifulSoup(html_text, "html.parser")
    title_el = soup.find("title")
    title = title_el.get_text(" ", strip=True) if title_el else "Gemini 分享对话"
    title = re.sub(r"^(?:Google\s+)?Gemini\s*[-–—|:]\s*", "", title, flags=re.I)
    title = re.sub(r"\s*[-–—|]\s*(?:Google\s+)?Gemini\s*$", "", title, flags=re.I).strip()
    if not title or title.lower() in ("gemini", "google gemini"):
        h1 = soup.find("h1")
        if h1 and h1.get_text(strip=True):
            title = h1.get_text(" ", strip=True)
        else:
            title = "Gemini 分享对话"

    msgs = []

    # 优先按成对 conversation-container 或 turn 容器遍历
    turns = soup.select("div.conversation-container, share-turn-viewer, .share-turn")
    if turns:
        for turn in turns:
            # 用户提问
            q_el = turn.select_one(
                "user-query, .user-query, .query-text, [data-test-id='user-query']"
            )
            if q_el:
                q_md = html_to_markdown(q_el)
                if q_md:
                    msgs.append({
                        "role": "user",
                        "model": "Gemini",
                        "contents": [{"type": "text", "content": q_md}],
                        "created_at": "",
                    })
            # 模型回复
            r_el = turn.select_one(
                "model-response, .model-response-text, message-content, .markdown-main-panel"
            )
            if r_el:
                r_md = html_to_markdown(r_el)
                if r_md:
                    msgs.append({
                        "role": "assistant",
                        "model": "Gemini",
                        "contents": [{"type": "text", "content": r_md}],
                        "created_at": "",
                    })

    # 若未命中成对容器，按文档顺序找所有 user-query / model-response 标签
    if not msgs:
        nodes = soup.select("user-query, model-response, .query-text, .model-response-text")
        for node in nodes:
            tag_name = node.name.lower()
            classes = " ".join(node.get("class") or [])
            is_user = tag_name == "user-query" or "query-text" in classes
            md = html_to_markdown(node)
            if md:
                msgs.append({
                    "role": "user" if is_user else "assistant",
                    "model": "Gemini",
                    "contents": [{"type": "text", "content": md}],
                    "created_at": "",
                })

    if msgs:
        # 若标题仍是默认，用首条提问前 40 字
        if title == "Gemini 分享对话":
            first_q = next((m["contents"][0]["content"] for m in msgs if m["role"] == "user"), "")
            if first_q:
                title = first_q.splitlines()[0].lstrip("#* >-").strip()[:40] or title
        return title, msgs, "Headless Chromium (Gemini 角色 DOM→MD)"

    # 兜底：对 main 容器做 HTML→Markdown（至少保留代码块/表格/列表）
    main = soup.find("main") or soup.find("article") or soup.body
    if main:
        md = html_to_markdown(main)
        if md:
            return title, [{
                "role": "assistant",
                "model": "Gemini",
                "contents": [{"type": "text", "content": md}],
                "created_at": "",
            }], "Headless Chromium (Gemini DOM→MD 兜底)"

    return title, [], ""


# ---------------------------------------------------------------------------
# 7. DeepSeek 分享 API -> 统一 IR
# ---------------------------------------------------------------------------

def parse_deepseek_share_json(data: dict) -> tuple[str, list[dict]]:
    biz = (data.get("data") or {}).get("biz_data") or {}
    raw_msgs = biz.get("messages") or []
    title = (biz.get("title") or "").strip()
    msgs = []

    for m in raw_msgs:
        role_raw = (m.get("role") or "").upper()
        frags = m.get("fragments") or []
        ts = format_timestamp(m.get("inserted_at"))

        if role_raw == "USER":
            texts = [f.get("content", "").strip() for f in frags if (f.get("content") or "").strip()]
            if texts:
                user_text = "\n\n".join(texts)
                if not title or title == "Shared Conversation":
                    title = user_text.splitlines()[0][:40]
                msgs.append({
                    "role": "user",
                    "model": "DeepSeek",
                    "contents": [{"type": "text", "content": user_text}],
                    "created_at": ts,
                })
        else:
            contents = []
            for f in frags:
                c = (f.get("content") or "").strip()
                if not c:
                    continue
                ftype = (f.get("type") or "").upper()
                if ftype == "THINK":
                    contents.append({"type": "thinking", "content": c})
                else:
                    contents.append({"type": "text", "content": c})
            if contents:
                msgs.append({
                    "role": "assistant",
                    "model": "DeepSeek",
                    "contents": contents,
                    "created_at": ts,
                })

    return title or "DeepSeek 分享对话", msgs


# ---------------------------------------------------------------------------
# 8. Claude / Grok 分享页解析（角色 DOM -> Markdown）
# ---------------------------------------------------------------------------

def parse_generic_ai_share_html(html_text: str, url: str, platform: str) -> tuple[str, list[dict], str]:
    soup = BeautifulSoup(html_text, "html.parser")
    model_name = "Claude" if platform == "claude" else "Grok"
    title_el = soup.find("title")
    title = title_el.get_text(" ", strip=True) if title_el else f"{model_name} 分享对话"
    title = re.sub(rf"\s*[-|]\s*{model_name}\s*$", "", title, flags=re.I).strip() or f"{model_name} 分享对话"

    msgs = []
    if platform == "claude":
        nodes = soup.select("[data-testid='user-message'], .font-claude-message, [data-is-streaming]")
        for node in nodes:
            is_user = node.get("data-testid") == "user-message"
            md = html_to_markdown(node)
            if md:
                msgs.append({
                    "role": "user" if is_user else "assistant",
                    "model": "Claude",
                    "contents": [{"type": "text", "content": md}],
                    "created_at": "",
                })

    if msgs:
        return title, msgs, f"Headless Chromium ({model_name} 角色 DOM→MD)"

    main = soup.find("main") or soup.find("article") or soup.body
    if main:
        md = html_to_markdown(main)
        if md:
            return title, [{
                "role": "assistant",
                "model": model_name,
                "contents": [{"type": "text", "content": md}],
                "created_at": "",
            }], f"Headless Chromium ({model_name} DOM→MD 兜底)"

    return title, [], ""


# ---------------------------------------------------------------------------
# 9. Markdown -> 纯文本 TXT（对标 AI Exporter D2 / markdownToTxt）
# ---------------------------------------------------------------------------

def markdown_to_txt(md: str) -> str:
    """将 Markdown 脱标记转换为易读的纯文本 TXT"""
    text = md.replace("\r\n", "\n")
    # 折叠块标签转标题行
    text = re.sub(r"<details>\s*<summary>(.*?)</summary>", r"【\1】", text, flags=re.S)
    text = text.replace("</details>", "")
    # 代码块围栏：去掉 ```lang 行，保留代码正文
    text = re.sub(r"^`{3,}[a-zA-Z0-9_+#.-]*\s*$", "", text, flags=re.M)
    # 图片与链接
    text = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", lambda m: f"[图片: {m.group(1) or 'image'}] {m.group(2)}", text)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", text)
    # 标题去掉 #
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.M)
    # 引用去掉 >
    text = re.sub(r"^>\s?", "", text, flags=re.M)
    # 分隔线保留为简洁横线
    text = re.sub(r"^---+$", "--------------------", text, flags=re.M)
    # 行内格式：粗体、斜体、删除线、行内代码
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"~~(.+?)~~", r"\1", text)
    text = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    # 清理多余空行
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip() + "\n"

