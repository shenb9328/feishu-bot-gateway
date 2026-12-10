#!/usr/bin/env python3
"""
Web Clipper - 网页内容提取与 24 小时临时公网分享服务
监听 127.0.0.1:8768，由 Caddy 反代至 https://oci1.hugehot.com/clip/
"""

import datetime
import html
import json
import os
import re
import secrets
import shlex
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from bs4 import BeautifulSoup
from ai_exporter_parser import (
    detect_ai_platform,
    markdown_to_txt,
    parse_chatgpt_share_html,
    parse_deepseek_share_json,
    parse_gemini_share_html,
    parse_generic_ai_share_html,
    render_ir_to_markdown,
)

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
IMG_DIR = DATA_DIR / "img"
PDF_DIR = DATA_DIR / "pdf"
DOCX_DIR = DATA_DIR / "docx"
DATA_DIR.mkdir(parents=True, exist_ok=True)
IMG_DIR.mkdir(parents=True, exist_ok=True)
PDF_DIR.mkdir(parents=True, exist_ok=True)
DOCX_DIR.mkdir(parents=True, exist_ok=True)

HOST = "127.0.0.1"
PORT = 8768
TTL_SECONDS = 24 * 3600  # 24 小时自动清理
PUBLIC_BASE = "https://my.hugehot.com/clip"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


def cleanup_expired():
    """删除超过 24 小时的临时文件、图片、PDF 和 DOCX"""
    now = time.time()
    for p in list(DATA_DIR.glob("*.md")) + list(DATA_DIR.glob("*.txt")) + list(IMG_DIR.glob("*")) + list(PDF_DIR.glob("*.pdf")) + list(DOCX_DIR.glob("*.docx")):
        try:
            if p.is_file() and now - p.stat().st_mtime > TTL_SECONDS:
                p.unlink(missing_ok=True)
        except Exception:
            pass


def cleanup_loop():
    while True:
        cleanup_expired()
        time.sleep(600)


def is_wechat_url(url: str) -> bool:
    host = urllib.parse.urlparse(url).netloc.lower()
    return any(
        d in host
        for d in ("mp.weixin.qq.com", "weixin.qq.com", "weixin110.qq.com")
    )


def is_chatgpt_share_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    return host in ("chatgpt.com", "chat.openai.com") and "/share/" in parsed.path


def is_deepseek_share_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    return parsed.netloc.lower() == "chat.deepseek.com" and "/share/" in parsed.path


def needs_browser_render(url: str) -> bool:
    host = urllib.parse.urlparse(url).netloc.lower()
    return any(
        d in host
        for d in (
            "share.gemini.google",
            "gemini.google.com",
            "chatgpt.com",
            "chat.openai.com",
            "claude.ai",
            "x.com",
            "twitter.com",
        )
    )


def fetch_http(url: str, timeout: int = 15) -> tuple[str, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        final_url = resp.geturl()
        raw = resp.read()
        encoding = resp.headers.get_content_charset() or "utf-8"
        return final_url, raw.decode(encoding, errors="ignore")


def fetch_via_nas_wechat_docker(url: str) -> tuple[str, str]:
    """通过 NAS 宿主机（国内家宽 IP）抓取微信网页内容（纯程序）"""
    remote_cmd = (
        f"curl -sSL --max-time 20 "
        f"-A {shlex.quote(USER_AGENT)} "
        f"-H 'Accept-Language: zh-CN,zh;q=0.9' "
        f"{shlex.quote(url)}"
    )
    cmd = [
        "ssh",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "BatchMode=yes",
        "nas-cf",
        remote_cmd,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0 or not res.stdout.strip():
        raise RuntimeError(f"NAS 抓取失败: {res.stderr.strip()[:200]}")
    return url, res.stdout


def fetch_via_nas_phone_cdp(url: str) -> str:
    """兜底：通过 NAS 连接的物理手机（LG G8 Cromite CDP）渲染并提取完整 DOM"""
    remote_cmd = f"python3 ~/phone_cdp_clip.py --html {shlex.quote(url)}"
    cmd = [
        "ssh",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "BatchMode=yes",
        "nas-cf",
        remote_cmd,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    if res.returncode != 0 or not res.stdout.strip():
        raise RuntimeError(f"手机 Cromite 兜底抓取失败: {res.stderr.strip()[:200]}")
    return res.stdout


def fetch_via_chromium(url: str, budget_ms: int = 15000) -> str:
    """使用本机无头 Chromium 渲染 SPA 页面（Gemini / ChatGPT 等）"""
    cmd = [
        "/usr/local/bin/chromium",
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--window-size=1280,10000",
        f"--virtual-time-budget={budget_ms}",
        "--dump-dom",
        url,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    if res.returncode != 0 or not res.stdout.strip():
        raise RuntimeError(f"Chromium 渲染失败: {res.stderr.strip()[:200]}")
    return res.stdout


def extract_clean_paragraphs(container) -> str:
    """按块级元素分段，内联标签（span/strong/a 等）无缝拼接，避免微信排版被拆碎"""
    for tag in container(["script", "style", "noscript", "svg"]):
        tag.decompose()
    for br in container.find_all("br"):
        br.replace_with("\n")
    block_tags = {
        "p", "div", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6",
        "li", "blockquote", "pre", "tr", "hr",
    }
    for tag in container.find_all(block_tags):
        tag.insert_before("\n")
        tag.insert_after("\n")
    raw_text = container.get_text("")
    lines = []
    for line in raw_text.splitlines():
        s = re.sub(r"[ \t\u00a0\u200b]+", " ", line).strip()
        if s:
            lines.append(s)
    return "\n\n".join(lines)


def download_wechat_image(img_url: str, clip_id: str, idx: int) -> str:
    """下载微信公众号图片到临时目录，返回公网可读无防盗链链接"""
    if img_url.startswith("//"):
        img_url = "https:" + img_url
    req = urllib.request.Request(
        img_url,
        headers={
            "User-Agent": USER_AGENT,
            "Referer": "https://mp.weixin.qq.com/",
        },
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        data = resp.read()
        if len(data) < 512:
            return ""
        ctype = (resp.headers.get("Content-Type") or "").lower()
        ext = "jpg"
        if "png" in ctype or "wx_fmt=png" in img_url:
            ext = "png"
        elif "webp" in ctype or "wx_fmt=webp" in img_url:
            ext = "webp"
        elif "gif" in ctype or "wx_fmt=gif" in img_url:
            ext = "gif"
        fname = f"{clip_id}_{idx}.{ext}"
        (IMG_DIR / fname).write_bytes(data)
        return f"{PUBLIC_BASE}/img/{fname}"


def extract_wechat_article(html_text: str, url: str, clip_id: str) -> tuple[str, str]:
    soup = BeautifulSoup(html_text, "html.parser")

    # 标题
    title = ""
    m_title = re.search(r"var\s+msg_title\s*=\s*['\"](.*?)['\"]", html_text)
    if m_title and m_title.group(1).strip():
        title = html.unescape(m_title.group(1)).strip()
    if not title:
        h1 = soup.find(id="activity-name") or soup.find("h1") or soup.find("title")
        if h1:
            title = h1.get_text(" ", strip=True)

    # 公众号名称
    nick = ""
    m_nick = re.search(r'var\s+nickname\s*=\s*htmlDecode\("(.*?)"\)', html_text)
    if m_nick:
        nick = html.unescape(m_nick.group(1)).strip()
    if not nick:
        js_name = soup.find(id="js_name")
        if js_name:
            nick = js_name.get_text(" ", strip=True)

    # 正文
    content_el = soup.find(id="js_content")
    if not content_el or not content_el.get_text(strip=True):
        # 检查是否触发了微信环境异常/验证
        plain = soup.get_text("\n", strip=True)
        if any(k in plain for k in ("环境异常", "去验证", "访问过于频繁", "请在微信客户端打开")):
            raise RuntimeError("微信页面要求人工验证或限制了当前环境访问，无法自动读取。")

        # 兼容微信「小绿书 / 图文动态」：文字在 og:description / msg_desc，图片在 picture_page_info_list
        og_title = soup.find("meta", property="og:title")
        if (not title or title == "微信页面") and og_title and og_title.get("content"):
            title = html.unescape(og_title["content"]).strip()
        og_desc = soup.find("meta", property="og:description") or soup.find("meta", attrs={"name": "description"})
        desc_text = html.unescape(og_desc["content"]).strip() if (og_desc and og_desc.get("content")) else ""

        pic_urls = re.findall(r"cdn_url\s*:\s*JsDecode\('([^']+)'\)", html_text)
        if not pic_urls:
            pic_urls = re.findall(r'"cdn_url"\s*:\s*"(https?://mmbiz\.qpic\.cn[^"]+)"', html_text)

        img_md_lines = []
        img_idx = 0
        for raw_u in pic_urls[:30]:
            u = raw_u.replace("\\x26amp;", "&").replace("\\x26", "&").replace("\\/", "/")
            img_idx += 1
            try:
                local_url = download_wechat_image(u, clip_id, img_idx)
                if local_url:
                    img_md_lines.append(f"![图片{img_idx}]({local_url})")
            except Exception:
                pass

        if desc_text or img_md_lines:
            header_meta = f"- **来源公众号**：{nick}\n" if nick else ""
            header_meta += f"- **原始链接**：{url}\n"
            if img_idx > 0:
                header_meta += f"- **包含图片**：{img_idx} 张（已本地化，无防盗链，24小时后同步清空）\n"
            parts = []
            if desc_text:
                parts.append(desc_text)
            if img_md_lines:
                parts.extend(img_md_lines)
            return title or (f"{nick} - 微信图文" if nick else "微信图文"), header_meta + "\n---\n\n" + "\n\n".join(parts)

        raise RuntimeError("该微信链接不包含文章正文（可能是纯视频、小程序或需微信内打开的页面），无法自动提取。")

    # 提取并本地化正文图片（保持在原段落位置，解决微信防盗链，24h 自动清空）
    img_idx = 0
    for img in content_el.find_all("img"):
        if img_idx >= 30:
            break
        img_url = (img.get("data-src") or img.get("src") or "").strip()
        if not img_url or img_url.startswith("data:"):
            continue
        img_idx += 1
        try:
            local_url = download_wechat_image(img_url, clip_id, img_idx)
            if local_url:
                img.replace_with(f"\n![图片{img_idx}]({local_url})\n")
        except Exception:
            pass

    body = extract_clean_paragraphs(content_el)
    header_meta = f"- **来源公众号**：{nick}\n" if nick else ""
    header_meta += f"- **原始链接**：{url}\n"
    if img_idx > 0:
        header_meta += f"- **包含图片**：{img_idx} 张（已本地化，无防盗链，24小时后同步清空）\n"
    return title or (f"{nick} - 微信文章" if nick else "微信文章"), header_meta + "\n---\n\n" + body


def clean_generic_html(html_text: str) -> str:
    soup = BeautifulSoup(html_text, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "header"]):
        tag.decompose()

    # 优先找主内容区
    main = (
        soup.find("main")
        or soup.find("article")
        or soup.find(attrs={"role": "main"})
        or soup.body
        or soup
    )
    text = extract_clean_paragraphs(main)
    seen_noise = {"Sign in", "Log in", "Created with", "Skip to main content"}
    lines = [
        l for l in text.split("\n\n")
        if l.strip() and l.strip() not in seen_noise
    ]
    return "\n\n".join(lines)


def extract_title(html_text: str) -> str:
    soup = BeautifulSoup(html_text, "html.parser")
    if soup.title and soup.title.string:
        t = soup.title.string.strip()
        if t and t not in ("Gemini - direct access to Google AI", "\u200eGemini - direct access to Google AI"):
            return t
    h1 = soup.find("h1")
    if h1:
        return h1.get_text(" ", strip=True)
    return "网页内容提取"


def extract_chatgpt_share(html_text: str, url: str) -> tuple[str, str]:
    """借鉴 AI Exporter：ChatGPT 分享页 mapping 树线性化 / DOM 角色解析 -> 统一 IR -> Markdown"""
    title, msgs, sub_method = parse_chatgpt_share_html(html_text, url)
    if msgs:
        body = render_ir_to_markdown(msgs, url, sub_method)
        if body:
            return title, body
    # 兜底走通用 DOM 清洗
    return title, (
        f"- **原始链接**：{url}\n"
        f"- **抓取方式**：Headless Chromium 浏览器\n\n---\n\n"
        + clean_generic_html(html_text)
    )


def fetch_deepseek_share(url: str) -> tuple[str, str]:
    """通过 NAS 国内家宽调用 DeepSeek 公开分享接口，归一化为统一 IR 并渲染 Markdown"""
    parsed = urllib.parse.urlparse(url)
    m = re.search(r"/share/([A-Za-z0-9_-]+)", parsed.path)
    if not m:
        raise ValueError("无法解析 DeepSeek 分享 ID")
    share_id = m.group(1)
    api_url = f"https://chat.deepseek.com/api/v0/share/content?share_id={share_id}"
    _, raw_json = fetch_via_nas_wechat_docker(api_url)
    data = json.loads(raw_json)
    title, msgs = parse_deepseek_share_json(data)
    if not msgs:
        raise RuntimeError("DeepSeek 分享内容为空或已失效")
    body = render_ir_to_markdown(msgs, url, "NAS 国内家宽 + DeepSeek 分享 API (IR)")
    if not body:
        raise RuntimeError("未能从 DeepSeek 分享中提取到有效对话")
    return title, body


def generate_wechat_pdf(clip_id: str, title: str, md_body: str) -> str:
    """将微信文章文字与本地化图片渲染为内嵌图片的 PDF（供上传给 AI 看图）"""
    blocks_html = []
    img_pat = re.compile(r"^!\[([^\]]*)\]\(" + re.escape(PUBLIC_BASE) + r"/img/([^)]+)\)$")
    for para in md_body.split("\n\n"):
        s = para.strip()
        if not s or s == "---":
            continue
        m = img_pat.match(s)
        if m:
            alt, fname = m.group(1), m.group(2)
            local_img = IMG_DIR / fname
            if local_img.exists():
                blocks_html.append(
                    f'<figure><img src="file://{local_img}" alt="{html.escape(alt)}" /></figure>'
                )
        else:
            blocks_html.append(f"<p>{html.escape(s)}</p>")

    doc_html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <title>{html.escape(title)}</title>
  <style>
    body {{
      font-family: "Noto Sans CJK SC", "WenQuanYi Micro Hei", "PingFang SC", "Microsoft YaHei", sans-serif;
      color: #111827;
      line-height: 1.75;
      font-size: 14px;
      margin: 24px 32px;
    }}
    h1 {{ font-size: 20px; margin-bottom: 14px; border-bottom: 1px solid #e5e7eb; padding-bottom: 8px; }}
    p {{ margin: 0 0 12px 0; white-space: pre-wrap; word-break: break-word; }}
    figure {{ margin: 14px 0; text-align: center; page-break-inside: avoid; }}
    img {{ max-width: 100%; height: auto; border-radius: 4px; }}
  </style>
</head>
<body>
  <h1>{html.escape(title)}</h1>
  {''.join(blocks_html)}
</body>
</html>"""

    tmp_html = PDF_DIR / f"{clip_id}.html"
    out_pdf = PDF_DIR / f"{clip_id}.pdf"
    try:
        tmp_html.write_text(doc_html, encoding="utf-8")
        cmd = [
            "/usr/local/bin/chromium",
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--no-pdf-header-footer",
            f"--print-to-pdf={out_pdf}",
            f"file://{tmp_html}",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if res.returncode == 0 and out_pdf.exists() and out_pdf.stat().st_size > 1000:
            # 按平衡算法压缩生成的微信图文 PDF
            try:
                import sys
                _fa_dir = "/home/shenb/.gemini/antigravity-cli/scratch/feishu_agent"
                if _fa_dir not in sys.path:
                    sys.path.insert(0, _fa_dir)
                import pdf_tools
                cmp_pdf = PDF_DIR / f"{clip_id}_cmp.pdf"
                cmp_res = pdf_tools.compress_pdf_balanced(str(out_pdf), str(cmp_pdf))
                if cmp_res.get("ok") and cmp_pdf.exists() and cmp_pdf.stat().st_size > 1000:
                    cmp_pdf.replace(out_pdf)
            except Exception as _cmp_err:
                print(f"[WebClipper] PDF balanced compress skipped: {_cmp_err}", flush=True)
            return f"{PUBLIC_BASE}/pdf/{clip_id}.pdf"
    except Exception:
        pass
    finally:
        tmp_html.unlink(missing_ok=True)
    return ""


def process_url(url: str) -> dict:
    url = url.strip()
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("请输入有效的 http:// 或 https:// 网页地址")

    clip_id = secrets.token_urlsafe(6).replace("-", "").replace("_", "")[:8]
    method = ""
    title = ""
    body = ""

    if is_wechat_url(url):
        # 1) 优先通过 NAS 家宽 curl 抓取；2) 失败降级 OCI-1 HTTP；3) 仍失败或遇风控时兜底走 NAS 手机 Cromite CDP
        last_err = None
        for step_name, fetcher in (
            ("NAS 国内家宽", lambda: fetch_via_nas_wechat_docker(url)[1]),
            ("OCI-1 HTTP (降级)", lambda: fetch_http(url)[1]),
            ("NAS 手机 Cromite (兜底)", lambda: fetch_via_nas_phone_cdp(url)),
        ):
            try:
                raw_html = fetcher()
                title, body = extract_wechat_article(raw_html, url, clip_id)
                method = step_name
                break
            except Exception as e:
                last_err = e
        else:
            raise last_err or RuntimeError("微信文章抓取失败")
    elif is_deepseek_share_url(url):
        method = "NAS 国内家宽 (DeepSeek API)"
        title, body = fetch_deepseek_share(url)
    elif is_chatgpt_share_url(url):
        dom = fetch_via_chromium(url, budget_ms=8000)
        method = "Headless Chromium (ChatGPT IR)"
        title, body = extract_chatgpt_share(dom, url)
    elif detect_ai_platform(url) in ("gemini", "claude", "grok"):
        platform = detect_ai_platform(url)
        dom = fetch_via_chromium(url)
        if platform == "gemini":
            title, msgs, sub_method = parse_gemini_share_html(dom, url)
        else:
            title, msgs, sub_method = parse_generic_ai_share_html(dom, url, platform)
        if msgs:
            method = sub_method or f"Headless Chromium ({platform} IR)"
            body = render_ir_to_markdown(msgs, url, method)
        else:
            method = "Headless Chromium 浏览器"
            title = extract_title(dom)
            body = f"- **原始链接**：{url}\n- **抓取方式**：{method}\n\n---\n\n" + clean_generic_html(dom)
    elif needs_browser_render(url):
        dom = fetch_via_chromium(url)
        method = "Headless Chromium 浏览器"
        title = extract_title(dom)
        body = f"- **原始链接**：{url}\n- **抓取方式**：{method}\n\n---\n\n" + clean_generic_html(dom)
    else:
        try:
            _, raw_html = fetch_http(url)
            cleaned = clean_generic_html(raw_html)
            if len(cleaned) < 200:
                dom = fetch_via_chromium(url)
                method = "Headless Chromium 浏览器"
                title = extract_title(dom)
                body = f"- **原始链接**：{url}\n- **抓取方式**：{method}\n\n---\n\n" + clean_generic_html(dom)
            else:
                method = "HTTP 直连"
                title = extract_title(raw_html)
                body = f"- **原始链接**：{url}\n- **抓取方式**：{method}\n\n---\n\n" + cleaned
        except Exception:
            try:
                dom = fetch_via_chromium(url)
                method = "Headless Chromium 浏览器"
            except Exception:
                dom = fetch_via_nas_phone_cdp(url)
                method = "NAS 手机 Cromite (兜底)"
            title = extract_title(dom)
            body = f"- **原始链接**：{url}\n- **抓取方式**：{method}\n\n---\n\n" + clean_generic_html(dom)

    if not body.strip():
        raise RuntimeError("未能提取到有效正文内容")

    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    expire = now + datetime.timedelta(hours=24)

    md_content = (
        f"# {title}\n\n"
        f"- **提取时间**：{now.strftime('%Y-%m-%d %H:%M:%S')} (UTC+8)\n"
        f"- **过期时间**：{expire.strftime('%Y-%m-%d %H:%M:%S')} (24小时后自动清空)\n"
        f"{body}\n"
    )

    out_file = DATA_DIR / f"{clip_id}.md"
    out_file.write_text(md_content, encoding="utf-8")

    txt_content = markdown_to_txt(md_content)
    txt_file = DATA_DIR / f"{clip_id}.txt"
    txt_file.write_text(txt_content, encoding="utf-8")

    pdf_url = ""
    if is_wechat_url(url):
        pdf_url = generate_wechat_pdf(clip_id, title, body)

    return {
        "ok": True,
        "id": clip_id,
        "title": title,
        "method": method,
        "raw_url": f"{PUBLIC_BASE}/raw/{clip_id}.md",
        "txt_url": f"{PUBLIC_BASE}/raw/{clip_id}.txt",
        "pdf_url": pdf_url,
        "view_url": f"{PUBLIC_BASE}/view/{clip_id}",
        "expires_at": expire.strftime("%Y-%m-%d %H:%M:%S"),
        "preview": md_content[:2000],
        "length": len(md_content),
    }


INDEX_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>网页内容提取与临时分享 | oci1.hugehot.com</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #090d16;
      color: #f8fafc;
      min-height: 100vh;
      display: flex;
      justify-content: center;
      padding: 2.5rem 1.25rem;
    }
    .wrap { width: 100%; max-width: 780px; }
    h1 {
      font-size: 1.9rem;
      margin-bottom: 0.5rem;
      background: linear-gradient(135deg, #6366f1, #8b5cf6, #d946ef);
      -webkit-background-clip: text;
      -webkit-text-fill-color: transparent;
    }
    .sub { color: #94a3b8; font-size: 0.92rem; margin-bottom: 1.5rem; line-height: 1.5; }
    .box {
      background: rgba(17, 24, 39, 0.85);
      border: 1px solid rgba(255,255,255,0.1);
      border-radius: 16px;
      padding: 1.4rem;
    }
    .row { display: flex; gap: 0.75rem; }
    input[type="url"] {
      flex: 1;
      padding: 0.85rem 1rem;
      border-radius: 10px;
      border: 1px solid rgba(255,255,255,0.15);
      background: #0f172a;
      color: #f8fafc;
      font-size: 0.95rem;
      outline: none;
    }
    input[type="url"]:focus { border-color: #6366f1; }
    button {
      padding: 0.85rem 1.4rem;
      border-radius: 10px;
      border: none;
      background: linear-gradient(135deg, #6366f1, #8b5cf6);
      color: #fff;
      font-weight: 600;
      font-size: 0.95rem;
      cursor: pointer;
      white-space: nowrap;
    }
    button:disabled { opacity: 0.55; cursor: not-allowed; }
    .status { margin-top: 1rem; font-size: 0.9rem; color: #94a3b8; }
    .status.err { color: #fca5a5; }
    .result {
      margin-top: 1.25rem;
      display: none;
      background: rgba(15, 23, 42, 0.9);
      border: 1px solid rgba(99,102,241,0.35);
      border-radius: 12px;
      padding: 1.2rem;
    }
    .link-row {
      display: flex;
      align-items: center;
      gap: 0.6rem;
      margin: 0.65rem 0;
      flex-wrap: wrap;
    }
    .link-box {
      flex: 1;
      min-width: 220px;
      padding: 0.6rem 0.85rem;
      background: #090d16;
      border: 1px solid rgba(255,255,255,0.12);
      border-radius: 8px;
      color: #34d399;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 0.85rem;
      word-break: break-all;
      text-decoration: none;
    }
    .copy-btn {
      padding: 0.55rem 0.95rem;
      font-size: 0.85rem;
      background: rgba(16,185,129,0.2);
      border: 1px solid rgba(16,185,129,0.45);
      color: #6ee7b7;
    }
    .meta { font-size: 0.82rem; color: #94a3b8; margin-bottom: 0.75rem; }
    pre {
      margin-top: 0.75rem;
      padding: 1rem;
      background: #090d16;
      border-radius: 8px;
      border: 1px solid rgba(255,255,255,0.08);
      white-space: pre-wrap;
      word-break: break-word;
      font-size: 0.84rem;
      line-height: 1.55;
      color: #cbd5e1;
      max-height: 420px;
      overflow-y: auto;
    }
    .back { display: inline-block; margin-top: 1.25rem; color: #818cf8; text-decoration: none; font-size: 0.88rem; }
  </style>
</head>
<body>
  <div class="wrap">
    <h1>网页内容提取 & 24h 临时分享</h1>
    <p class="sub">输入微信公众号、Gemini/ChatGPT 分享链接或任意网页地址，纯程序自动提取正文并生成公网可读的临时 Markdown 链接（24 小时后自动清空），方便直接发给其他 AI 阅读。</p>
    <div class="box">
      <form id="f" class="row">
        <input id="url" type="url" placeholder="粘贴网页链接，例如 https://mp.weixin.qq.com/s/... 或 https://share.gemini.google/..." required />
        <button id="btn" type="submit">提取并生成链接</button>
      </form>
      <div id="status" class="status"></div>
      <div id="result" class="result">
        <div class="meta" id="meta"></div>
        <div style="font-size:0.85rem;color:#cbd5e1;margin-bottom:0.25rem;">公网纯文本链接（推荐直接发给其他 AI）：</div>
        <div class="link-row">
          <a id="raw-link" class="link-box" target="_blank" rel="noopener"></a>
          <button type="button" class="copy-btn" id="copy-raw">复制链接</button>
        </div>
        <div id="pdf-wrap" style="display:none;margin-top:0.65rem;">
          <div style="font-size:0.85rem;color:#cbd5e1;margin-bottom:0.25rem;">内嵌图片 PDF（下载后直接拖给 Gemini / ChatGPT 即可看图）：</div>
          <div class="link-row">
            <a id="pdf-link" class="link-box" target="_blank" rel="noopener"></a>
            <button type="button" class="copy-btn" id="copy-pdf">复制 PDF 链接</button>
          </div>
        </div>
        <div style="font-size:0.85rem;color:#cbd5e1;margin-top:0.5rem;">内容预览：</div>
        <pre id="preview"></pre>
      </div>
    </div>
    <a class="back" href="/">&larr; 返回集群导航看板</a>
  </div>
  <script>
    const f = document.getElementById('f');
    const urlInput = document.getElementById('url');
    const btn = document.getElementById('btn');
    const statusEl = document.getElementById('status');
    const resultEl = document.getElementById('result');
    const metaEl = document.getElementById('meta');
    const rawLink = document.getElementById('raw-link');
    const copyRaw = document.getElementById('copy-raw');
    const pdfWrap = document.getElementById('pdf-wrap');
    const pdfLink = document.getElementById('pdf-link');
    const copyPdf = document.getElementById('copy-pdf');
    const previewEl = document.getElementById('preview');

    f.addEventListener('submit', async (e) => {
      e.preventDefault();
      const url = urlInput.value.trim();
      if (!url) return;
      btn.disabled = true;
      btn.textContent = '提取中...';
      statusEl.className = 'status';
      statusEl.textContent = '正在抓取并解析网页内容（动态页面可能需要 5~12 秒）...';
      resultEl.style.display = 'none';
      try {
        const res = await fetch('/clip/api/fetch', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ url })
        });
        const data = await res.json();
        if (!res.ok || !data.ok) {
          throw new Error(data.error || '提取失败');
        }
        statusEl.textContent = '提取成功！';
        metaEl.textContent = `方式：${data.method} · 字数：${data.length} · 过期时间：${data.expires_at}`;
        rawLink.href = data.raw_url;
        rawLink.textContent = data.raw_url;
        if (data.pdf_url) {
          pdfLink.href = data.pdf_url;
          pdfLink.textContent = data.pdf_url;
          pdfWrap.style.display = 'block';
        } else {
          pdfWrap.style.display = 'none';
        }
        previewEl.textContent = data.preview;
        resultEl.style.display = 'block';
      } catch (err) {
        statusEl.className = 'status err';
        statusEl.textContent = '失败：' + err.message;
      } finally {
        btn.disabled = false;
        btn.textContent = '提取并生成链接';
      }
    });

    copyRaw.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(rawLink.textContent);
        copyRaw.textContent = '已复制';
        setTimeout(() => (copyRaw.textContent = '复制链接'), 1500);
      } catch {
        prompt('请手动复制链接：', rawLink.textContent);
      }
    });

    copyPdf.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(pdfLink.textContent);
        copyPdf.textContent = '已复制';
        setTimeout(() => (copyPdf.textContent = '复制 PDF 链接'), 1500);
      } catch {
        prompt('请手动复制 PDF 链接：', pdfLink.textContent);
      }
    });
  </script>
</body>
</html>
"""


class ClipperHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, status: int, content_type: str, body: bytes):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path

        if path in ("/clip", "/clip/", "/"):
            self._send(200, "text/html; charset=utf-8", INDEX_HTML.encode("utf-8"))
            return

        m_raw = re.match(r"^/clip/raw/([A-Za-z0-9]{4,16})(\.md|\.txt)?$", path)
        if m_raw:
            clip_id = m_raw.group(1)
            ext = m_raw.group(2) or ".md"
            f = DATA_DIR / f"{clip_id}{ext}"
            if ext == ".txt" and not f.exists():
                f = DATA_DIR / f"{clip_id}.md"
            if not f.exists():
                self._send(404, "text/plain; charset=utf-8", "链接不存在或已超过 24 小时被自动清空。".encode("utf-8"))
                return
            if time.time() - f.stat().st_mtime > TTL_SECONDS:
                f.unlink(missing_ok=True)
                self._send(404, "text/plain; charset=utf-8", "链接已超过 24 小时并被自动清空。".encode("utf-8"))
                return
            self._send(200, "text/plain; charset=utf-8", f.read_bytes())
            return

        m_img = re.match(r"^/clip/img/([A-Za-z0-9_]+\.(?:jpg|jpeg|png|webp|gif))$", path)
        if m_img:
            fname = m_img.group(1)
            f = IMG_DIR / fname
            if not f.exists():
                self._send(404, "text/plain; charset=utf-8", b"Not Found")
                return
            if time.time() - f.stat().st_mtime > TTL_SECONDS:
                f.unlink(missing_ok=True)
                self._send(404, "text/plain; charset=utf-8", b"Expired")
                return
            ext = fname.rsplit(".", 1)[-1].lower()
            ctype_map = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif"}
            self._send(200, ctype_map.get(ext, "application/octet-stream"), f.read_bytes())
            return

        m_pdf = re.match(r"^/clip/pdf/([A-Za-z0-9]{4,16})(?:/([^/]+))?\.pdf$", path)
        if m_pdf:
            clip_id = m_pdf.group(1)
            dl_name = urllib.parse.unquote(m_pdf.group(2)) + ".pdf" if m_pdf.group(2) else f"{clip_id}.pdf"
            f = PDF_DIR / f"{clip_id}.pdf"
            if not f.exists():
                self._send(404, "text/plain; charset=utf-8", b"Not Found")
                return
            if time.time() - f.stat().st_mtime > TTL_SECONDS:
                f.unlink(missing_ok=True)
                self._send(404, "text/plain; charset=utf-8", b"Expired")
                return
            body = f.read_bytes()
            if m_pdf.group(2):
                encoded_name = urllib.parse.quote(dl_name)
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", f"attachment; filename=\"document.pdf\"; filename*=UTF-8''{encoded_name}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self._send(200, "application/pdf", body)
            return

        m_docx = re.match(r"^/clip/docx/([A-Za-z0-9]{4,16})(?:/([^/]+))?\.docx$", path)
        if m_docx:
            clip_id = m_docx.group(1)
            dl_name = urllib.parse.unquote(m_docx.group(2)) + ".docx" if m_docx.group(2) else f"{clip_id}.docx"
            f = DOCX_DIR / f"{clip_id}.docx"
            if not f.exists():
                self._send(404, "text/plain; charset=utf-8", b"Not Found")
                return
            if time.time() - f.stat().st_mtime > TTL_SECONDS:
                f.unlink(missing_ok=True)
                self._send(404, "text/plain; charset=utf-8", b"Expired")
                return
            body = f.read_bytes()
            encoded_name = urllib.parse.quote(dl_name)
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
            self.send_header("Content-Disposition", f"attachment; filename=\"document.docx\"; filename*=UTF-8''{encoded_name}")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        self._send(404, "text/plain; charset=utf-8", b"Not Found")

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path != "/clip/api/fetch":
            self._send(404, "application/json; charset=utf-8", b'{"ok":false,"error":"Not Found"}')
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(min(length, 65536))
            payload = json.loads(raw.decode("utf-8"))
            url = payload.get("url", "")
            result = process_url(url)
            self._send(200, "application/json; charset=utf-8", json.dumps(result, ensure_ascii=False).encode("utf-8"))
        except Exception as e:
            err = json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False).encode("utf-8")
            self._send(400, "application/json; charset=utf-8", err)


if __name__ == "__main__":
    t = threading.Thread(target=cleanup_loop, daemon=True)
    t.start()
    server = ThreadingHTTPServer((HOST, PORT), ClipperHandler)
    print(f"Web Clipper listening on http://{HOST}:{PORT}", flush=True)
    server.serve_forever()
