#!/usr/bin/env python3
"""
Markdown to Word (.docx) converter with strict formatting rules:
1. All bullet & numbered lists use Word automatic multilevel numbering: 1, 1.1, 1.1.1, ...
2. If the Markdown contains a table of contents / index, remove it and insert a Word automatic TOC field.
3. All fonts set to 微软雅黑 (Microsoft YaHei).
4. Page setup: A4 (21.0 x 29.7 cm), margins: top 3.7 cm, bottom 3.5 cm, left 2.8 cm, right 2.6 cm.
5. Every body paragraph starts with a Tab character (\t) for left indentation.
6. Bitmap images (jpg/png/webp/...) are embedded directly into Word, scaled to fit A4 content area.
7. Diagram code blocks (mermaid / svg) and .svg images are converted to native Word vector graphics (SVG + PNG fallback) sized appropriately for A4.
8. Strict anti-single-char-line formatting: widowControl + kinsoku + automatic subtle character-spacing tightening when a paragraph's last line would have only 1 character.
"""

import io
import math
import os
import re
import subprocess
import tempfile
import urllib.request
from typing import List, Optional, Tuple

from PIL import Image
from docx import Document
from docx.shared import Cm, Pt, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.opc.part import Part
from docx.opc.packuri import PackURI
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn, nsdecls

FONT_NAME = "微软雅黑"
A4_CONTENT_WIDTH_CM = 21.0 - 2.8 - 2.6   # 15.6 cm
A4_CONTENT_HEIGHT_CM = 29.7 - 3.7 - 3.5  # 22.5 cm
MAX_BITMAP_WIDTH_CM = 14.5
MAX_BITMAP_HEIGHT_CM = 18.0
MAX_VECTOR_WIDTH_CM = 13.5
MAX_VECTOR_HEIGHT_CM = 14.0

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MERMAID_JS_PATH = os.path.join(BASE_DIR, "vendor", "mermaid.min.js")
CHROMIUM_BIN = "/usr/local/bin/chromium"
SVG_REL_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"


def _set_rfonts(rPr, font_name: str = FONT_NAME):
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.insert(0, rFonts)
    rFonts.set(qn("w:ascii"), font_name)
    rFonts.set(qn("w:hAnsi"), font_name)
    rFonts.set(qn("w:eastAsia"), font_name)
    rFonts.set(qn("w:cs"), font_name)


def _apply_font_to_style(style, font_name: str = FONT_NAME, size_pt: Optional[float] = None, bold: Optional[bool] = None):
    style.font.name = font_name
    if size_pt is not None:
        style.font.size = Pt(size_pt)
    if bold is not None:
        style.font.bold = bold
    rPr = style._element.get_or_add_rPr()
    _set_rfonts(rPr, font_name)


def _configure_document_defaults(doc: Document):
    # 1. Page setup: A4, margins top 3.7cm, bottom 3.5cm, left 2.8cm, right 2.6cm
    for section in doc.sections:
        section.page_width = Cm(21.0)
        section.page_height = Cm(29.7)
        section.top_margin = Cm(3.7)
        section.bottom_margin = Cm(3.5)
        section.left_margin = Cm(2.8)
        section.right_margin = Cm(2.6)

    # 2. Set docDefaults font to 微软雅黑
    styles_el = doc.styles.element
    doc_defaults = styles_el.find(qn("w:docDefaults"))
    if doc_defaults is None:
        doc_defaults = OxmlElement("w:docDefaults")
        styles_el.insert(0, doc_defaults)
    rPrDefault = doc_defaults.find(qn("w:rPrDefault"))
    if rPrDefault is None:
        rPrDefault = OxmlElement("w:rPrDefault")
        doc_defaults.append(rPrDefault)
    rPr = rPrDefault.find(qn("w:rPr"))
    if rPr is None:
        rPr = OxmlElement("w:rPr")
        rPrDefault.append(rPr)
    _set_rfonts(rPr, FONT_NAME)

    # 3. Normal & Heading styles
    # 一级标题: 三号(16pt), 二级标题: 四号(14pt), 三级标题及正文: 小四(12pt), 表格: 五号(10.5pt)
    _apply_font_to_style(doc.styles["Normal"], FONT_NAME, size_pt=12)
    heading_sizes = {1: 16, 2: 14, 3: 12, 4: 12, 5: 12, 6: 12}
    for lvl, sz in heading_sizes.items():
        sname = f"Heading {lvl}"
        if sname in doc.styles:
            st = doc.styles[sname]
            _apply_font_to_style(st, FONT_NAME, size_pt=sz, bold=True)
            st.font.color.rgb = RGBColor(0x1F, 0x23, 0x29)

    # 4. Enable auto-update fields on open & set defaultTabStop (420 twips ~ 2 Chinese chars)
    settings_el = doc.settings.element
    if settings_el.find(qn("w:updateFields")) is None:
        upd = OxmlElement("w:updateFields")
        upd.set(qn("w:val"), "true")
        settings_el.append(upd)
    tab_stop = settings_el.find(qn("w:defaultTabStop"))
    if tab_stop is None:
        tab_stop = OxmlElement("w:defaultTabStop")
        settings_el.append(tab_stop)
    tab_stop.set(qn("w:val"), "420")


def _ensure_multilevel_abstract_num(doc: Document) -> int:
    """Create a 9-level decimal multilevel numbering definition (1, 1.1, 1.1.1, ...)."""
    numbering_part = doc.part.numbering_part
    numbering_el = numbering_part.numbering_definitions._numbering

    existing_ids = []
    for an in numbering_el.findall(qn("w:abstractNum")):
        val = an.get(qn("w:abstractNumId"))
        if val is not None and val.isdigit():
            existing_ids.append(int(val))
    abstract_id = (max(existing_ids) + 1) if existing_ids else 10

    lvls_xml = []
    for ilvl in range(9):
        lvl_text = ".".join(f"%{i + 1}" for i in range(ilvl + 1))
        left_indent = 420 + ilvl * 360
        hanging = 360
        lvls_xml.append(
            f'<w:lvl w:ilvl="{ilvl}">'
            f'  <w:start w:val="1"/>'
            f'  <w:numFmt w:val="decimal"/>'
            f'  <w:lvlText w:val="{lvl_text}"/>'
            f'  <w:lvlJc w:val="left"/>'
            f'  <w:pPr>'
            f'    <w:ind w:left="{left_indent}" w:hanging="{hanging}"/>'
            f'  </w:pPr>'
            f'  <w:rPr>'
            f'    <w:rFonts w:ascii="{FONT_NAME}" w:hAnsi="{FONT_NAME}" w:eastAsia="{FONT_NAME}" w:cs="{FONT_NAME}"/>'
            f'  </w:rPr>'
            f'</w:lvl>'
        )

    abstract_xml = (
        f'<w:abstractNum {nsdecls("w")} w:abstractNumId="{abstract_id}">'
        f'  <w:multiLevelType w:val="multilevel"/>'
        f'  {"".join(lvls_xml)}'
        f'</w:abstractNum>'
    )
    abstract_el = parse_xml(abstract_xml)

    first_num = numbering_el.find(qn("w:num"))
    if first_num is not None:
        first_num.addprevious(abstract_el)
    else:
        numbering_el.append(abstract_el)

    return abstract_id


def _create_new_num_instance(doc: Document, abstract_id: int) -> int:
    numbering_el = doc.part.numbering_part.numbering_definitions._numbering
    existing_num_ids = []
    for n in numbering_el.findall(qn("w:num")):
        val = n.get(qn("w:numId"))
        if val is not None and val.isdigit():
            existing_num_ids.append(int(val))
    num_id = (max(existing_num_ids) + 1) if existing_num_ids else 10

    num_xml = (
        f'<w:num {nsdecls("w")} w:numId="{num_id}">'
        f'  <w:abstractNumId w:val="{abstract_id}"/>'
        f'  <w:lvlOverride w:ilvl="0"><w:startOverride w:val="1"/></w:lvlOverride>'
        f'</w:num>'
    )
    numbering_el.append(parse_xml(num_xml))
    return num_id


def _apply_list_numbering(paragraph, num_id: int, ilvl: int):
    ilvl = max(0, min(8, ilvl))
    pPr = paragraph._p.get_or_add_pPr()
    numPr = pPr.find(qn("w:numPr"))
    if numPr is not None:
        pPr.remove(numPr)
    numPr = OxmlElement("w:numPr")
    ilvl_el = OxmlElement("w:ilvl")
    ilvl_el.set(qn("w:val"), str(ilvl))
    numId_el = OxmlElement("w:numId")
    numId_el.set(qn("w:val"), str(num_id))
    numPr.append(ilvl_el)
    numPr.append(numId_el)
    pPr.append(numPr)


def _apply_anti_orphan_formatting(paragraph, plain_text: str, font_size_pt: float = 11.0, has_leading_tab: bool = True):
    """
    Prevent 1-character orphan lines:
    1. Enable Word widowControl + kinsoku (CJK line-break rules).
    2. Estimate wrapped line length on A4 content width (15.6 cm). If the last line would
       hold ~1 character (or 1 char + punctuation), tighten character spacing slightly (-6 twips = -0.3pt)
       so the single character pulls back cleanly onto the previous line.
    """
    pPr = paragraph._p.get_or_add_pPr()
    if pPr.find(qn("w:widowControl")) is None:
        pPr.append(OxmlElement("w:widowControl"))
    if pPr.find(qn("w:kinsoku")) is None:
        pPr.append(OxmlElement("w:kinsoku"))

    # Calculate approximate visual character units (1 CJK char = 1.0, ASCII = 0.5)
    units = 2.0 if has_leading_tab else 0.0
    for ch in plain_text:
        if ord(ch) > 127:
            units += 1.0
        else:
            units += 0.5

    # 1 pt = 0.0352778 cm; A4 content width = 15.6 cm
    chars_per_line = A4_CONTENT_WIDTH_CM / (font_size_pt * 0.0352778)
    if units > chars_per_line:
        rem = units % chars_per_line
        # If remainder is > 0 and <= 2.2 units (e.g. 1 CJK char, or 1 CJK char + punctuation), tighten spacing
        if 0 < rem <= 2.2:
            for run in paragraph.runs:
                rPr = run._r.get_or_add_rPr()
                sp = rPr.find(qn("w:spacing"))
                if sp is None:
                    sp = OxmlElement("w:spacing")
                    rPr.append(sp)
                sp.set(qn("w:val"), "-6")


def _add_word_toc(doc: Document):
    """Insert a Word automatic Table of Contents (TOC) field isolated by page breaks before and after."""
    if len(doc.paragraphs) > 0 or len(doc.tables) > 0:
        doc.add_page_break()

    title_p = doc.add_paragraph()
    title_p.paragraph_format.space_before = Pt(6)
    title_p.paragraph_format.space_after = Pt(6)
    title_run = title_p.add_run("目录")
    title_run.bold = True
    title_run.font.name = FONT_NAME
    title_run.font.size = Pt(16)
    _set_rfonts(title_run._r.get_or_add_rPr(), FONT_NAME)

    p = doc.add_paragraph()
    p.paragraph_format.space_after = Pt(12)

    run_begin = p.add_run()
    fld_begin = OxmlElement("w:fldChar")
    fld_begin.set(qn("w:fldCharType"), "begin")
    run_begin._r.append(fld_begin)

    run_instr = p.add_run()
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = ' TOC \\o "1-3" \\h \\z \\u '
    run_instr._r.append(instr)

    run_sep = p.add_run()
    fld_sep = OxmlElement("w:fldChar")
    fld_sep.set(qn("w:fldCharType"), "separate")
    run_sep._r.append(fld_sep)

    run_placeholder = p.add_run("（在 Word 中打开时将自动更新目录，或右键点击此处选择“更新域”）")
    run_placeholder.font.name = FONT_NAME
    run_placeholder.font.size = Pt(10.5)
    run_placeholder.font.color.rgb = RGBColor(0x66, 0x66, 0x66)
    _set_rfonts(run_placeholder._r.get_or_add_rPr(), FONT_NAME)

    run_end = p.add_run()
    fld_end = OxmlElement("w:fldChar")
    fld_end.set(qn("w:fldCharType"), "end")
    run_end._r.append(fld_end)

    doc.add_page_break()


def _fit_dimensions_cm(px_w: float, px_h: float, max_w_cm: float, max_h_cm: float) -> Tuple[float, float]:
    """Scale pixel dimensions to fit within (max_w_cm, max_h_cm) while preserving aspect ratio."""
    if px_w <= 0 or px_h <= 0:
        return min(10.0, max_w_cm), min(6.0, max_h_cm)
    # Assume 96 DPI -> 1 px = 2.54 / 96 cm
    nat_w = px_w * 2.54 / 96.0
    nat_h = px_h * 2.54 / 96.0
    scale = min(max_w_cm / nat_w, max_h_cm / nat_h, 1.0)
    # Also ensure very tiny diagrams are not microscopic (at least 6cm wide if height permits)
    if nat_w * scale < 6.0 and (6.0 / nat_w) * nat_h <= max_h_cm:
        scale = 6.0 / nat_w
    return round(nat_w * scale, 2), round(nat_h * scale, 2)


def _embed_svg_vector(doc: Document, svg_bytes: bytes, png_fallback_bytes: bytes, width_cm: float, height_cm: float, svg_counter: List[int]):
    """
    Embed a native Word vector SVG graphic (asvg:svgBlip) with a PNG fallback into the document.
    Supported natively by Word 2016 / 2019 / 2021 / Microsoft 365 & WPS Office.
    """
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before = Pt(6)
    p.paragraph_format.space_after = Pt(6)
    run = p.add_run()

    # 1. Insert PNG fallback using standard python-docx API so drawing XML is valid
    inline_shape = run.add_picture(io.BytesIO(png_fallback_bytes), width=Cm(width_cm), height=Cm(height_cm))

    # 2. Add SVG part to the docx package and attach asvg:svgBlip extension to <a:blip>
    svg_counter[0] += 1
    partname = PackURI(f"/word/media/vector_{svg_counter[0]}.svg")
    svg_part = Part(partname, "image/svg+xml", svg_bytes, doc.part.package)
    rId = doc.part.relate_to(svg_part, SVG_REL_TYPE)

    blip = inline_shape._inline.graphic.graphicData.pic.blipFill.blip
    extLst = blip.find(qn("a:extLst"))
    if extLst is None:
        extLst = OxmlElement("a:extLst")
        blip.append(extLst)
    ext_xml = (
        f'<a:ext xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        f'uri="{{96DAC541-7B7A-43D3-8B79-37D633B846F1}}">'
        f'  <asvg:svgBlip xmlns:asvg="http://schemas.microsoft.com/office/drawing/2016/SVG/main" '
        f'  xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        f'  r:embed="{rId}"/>'
        f'</a:ext>'
    )
    extLst.append(parse_xml(ext_xml))


def _parse_svg_size(svg_text: str) -> Tuple[float, float]:
    vb = re.search(r'viewBox\s*=\s*["\']\s*[\d.-]+\s+[\d.-]+\s+([\d.]+)\s+([\d.]+)\s*["\']', svg_text)
    if vb:
        return float(vb.group(1)), float(vb.group(2))
    wm = re.search(r'\bwidth\s*=\s*["\']([\d.]+)', svg_text)
    hm = re.search(r'\bheight\s*=\s*["\']([\d.]+)', svg_text)
    if wm and hm:
        return float(wm.group(1)), float(hm.group(1))
    return 800.0, 500.0


def _render_svg_to_png_fallback(svg_text: str, px_w: float, px_h: float) -> bytes:
    """Render an SVG string to a PNG fallback using headless Chromium (or Pillow blank fallback)."""
    w = max(200, min(1600, int(math.ceil(px_w))))
    h = max(120, min(1600, int(math.ceil(px_h))))
    if os.path.exists(CHROMIUM_BIN):
        with tempfile.TemporaryDirectory() as td:
            html_path = os.path.join(td, "svg.html")
            png_path = os.path.join(td, "svg.png")
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(
                    f"<!doctype html><html><body style='margin:0;padding:0;background:#fff;'>"
                    f"{svg_text}</body></html>"
                )
            cmd = [
                CHROMIUM_BIN,
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                f"--window-size={w},{h}",
                f"--screenshot={png_path}",
                f"file://{html_path}",
            ]
            try:
                subprocess.run(cmd, capture_output=True, timeout=20)
                if os.path.exists(png_path) and os.path.getsize(png_path) > 100:
                    with open(png_path, "rb") as pf:
                        return pf.read()
            except Exception:
                pass
    # Minimal white PNG fallback if Chromium unavailable
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _render_mermaid_to_svg(mermaid_code: str) -> Optional[Tuple[bytes, bytes, float, float]]:
    """Render Mermaid diagram code to (svg_bytes, png_fallback_bytes, width_cm, height_cm)."""
    if not os.path.exists(CHROMIUM_BIN) or not os.path.exists(MERMAID_JS_PATH):
        return None
    with tempfile.TemporaryDirectory() as td:
        html_path = os.path.join(td, "mermaid.html")
        # Escape </script> if any
        safe_code = mermaid_code.replace("</script>", "<\\/script>")
        html_doc = f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<script src="file://{MERMAID_JS_PATH}"></script>
<style>body {{ margin: 0; padding: 8px; background: #fff; font-family: 'Microsoft YaHei', sans-serif; }}</style>
</head>
<body>
<div class="mermaid">{safe_code}</div>
<script>
mermaid.initialize({{ startOnLoad: true, theme: 'default', securityLevel: 'loose', fontFamily: 'Microsoft YaHei, sans-serif' }});
</script>
</body>
</html>"""
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html_doc)

        cmd = [
            CHROMIUM_BIN,
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--virtual-time-budget=5000",
            "--dump-dom",
            f"file://{html_path}",
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
            dom = res.stdout
            m = re.search(r"(<svg\b[^>]*>.*?</svg>)", dom, re.DOTALL)
            if not m:
                return None
            svg_text = m.group(1)
            if 'xmlns="http://www.w3.org/2000/svg"' not in svg_text:
                svg_text = svg_text.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1)
            px_w, px_h = _parse_svg_size(svg_text)
            w_cm, h_cm = _fit_dimensions_cm(px_w, px_h, MAX_VECTOR_WIDTH_CM, MAX_VECTOR_HEIGHT_CM)
            png_bytes = _render_svg_to_png_fallback(svg_text, px_w, px_h)
            return svg_text.encode("utf-8"), png_bytes, w_cm, h_cm
        except Exception as e:
            print(f"[Mermaid->SVG Error] {e}")
            return None


def _embed_markdown_image(doc: Document, src: str, md_dir: str, svg_counter: List[int]) -> bool:
    """Embed a bitmap or SVG image referenced in Markdown into the Word document."""
    raw_bytes: Optional[bytes] = None
    is_svg = src.lower().split("?")[0].endswith(".svg")

    try:
        if src.startswith(("http://", "https://")):
            req = urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "svg" in ctype:
                    is_svg = True
                raw_bytes = resp.read()
        else:
            img_path = src if os.path.isabs(src) else os.path.normpath(os.path.join(md_dir, src))
            if os.path.exists(img_path):
                with open(img_path, "rb") as f:
                    raw_bytes = f.read()
    except Exception as e:
        print(f"[Image Load Error] {src}: {e}")
        return False

    if not raw_bytes:
        return False

    if is_svg or raw_bytes.lstrip().startswith(b"<svg"):
        svg_text = raw_bytes.decode("utf-8", errors="ignore")
        px_w, px_h = _parse_svg_size(svg_text)
        w_cm, h_cm = _fit_dimensions_cm(px_w, px_h, MAX_VECTOR_WIDTH_CM, MAX_VECTOR_HEIGHT_CM)
        png_bytes = _render_svg_to_png_fallback(svg_text, px_w, px_h)
        _embed_svg_vector(doc, raw_bytes, png_bytes, w_cm, h_cm, svg_counter)
        return True

    # Bitmap image: inspect with Pillow, convert webp/etc. to PNG if needed, fit to A4
    try:
        im = Image.open(io.BytesIO(raw_bytes))
        px_w, px_h = im.size
        w_cm, h_cm = _fit_dimensions_cm(px_w, px_h, MAX_BITMAP_WIDTH_CM, MAX_BITMAP_HEIGHT_CM)
        fmt = (im.format or "").upper()
        if fmt not in ("JPEG", "PNG", "GIF", "BMP", "TIFF"):
            out_buf = io.BytesIO()
            im.convert("RGB").save(out_buf, format="PNG")
            img_stream = io.BytesIO(out_buf.getvalue())
        else:
            img_stream = io.BytesIO(raw_bytes)

        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_before = Pt(6)
        p.paragraph_format.space_after = Pt(6)
        p.add_run().add_picture(img_stream, width=Cm(w_cm), height=Cm(h_cm))
        return True
    except Exception as e:
        print(f"[Bitmap Embed Error] {src}: {e}")
        return False


LATEX_SYMBOL_MAP = {
    r"\times": "×",
    r"\div": "÷",
    r"\pm": "±",
    r"\mp": "∓",
    r"\cdot": "·",
    r"\le": "≤",
    r"\leq": "≤",
    r"\ge": "≥",
    r"\geq": "≥",
    r"\neq": "≠",
    r"\ne": "≠",
    r"\approx": "≈",
    r"\equiv": "≡",
    r"\sim": "∼",
    r"\propto": "∝",
    r"\infty": "∞",
    r"\rightarrow": "→",
    r"\to": "→",
    r"\leftarrow": "←",
    r"\Rightarrow": "⇒",
    r"\Leftrightarrow": "⇔",
    r"\sum": "∑",
    r"\prod": "∏",
    r"\int": "∫",
    r"\partial": "∂",
    r"\nabla": "∇",
    r"\sqrt": "√",
    r"\degree": "°",
    r"\circ": "°",
    r"\alpha": "α",
    r"\beta": "β",
    r"\gamma": "γ",
    r"\delta": "δ",
    r"\epsilon": "ε",
    r"\varepsilon": "ε",
    r"\zeta": "ζ",
    r"\eta": "η",
    r"\theta": "θ",
    r"\lambda": "λ",
    r"\mu": "μ",
    r"\nu": "ν",
    r"\xi": "ξ",
    r"\pi": "π",
    r"\rho": "ρ",
    r"\sigma": "σ",
    r"\tau": "τ",
    r"\phi": "φ",
    r"\varphi": "φ",
    r"\chi": "χ",
    r"\psi": "ψ",
    r"\omega": "ω",
    r"\Delta": "Δ",
    r"\Omega": "Ω",
    r"\Sigma": "Σ",
    r"\Pi": "Π",
    r"\Phi": "Φ",
    r"\Psi": "Ψ",
    r"\Lambda": "Λ",
    r"\Gamma": "Γ",
    r"\Theta": "Θ",
    r"\%": "%",
    r"\_": "_",
    r"\$": "$",
    r"\&": "&",
    r"\#": "#",
    r"\,": " ",
    r"\;": " ",
    r"\:": " ",
    r"\!": "",
    r"\quad": "  ",
    r"\qquad": "    ",
    r"\left": "",
    r"\right": "",
}


def _clean_latex_expr(expr: str) -> str:
    """Normalize LaTeX math expression into clean text with Unicode math symbols while preserving _{...} and ^{...}."""
    s = expr.strip()
    # Unwrap \text{...}, \mathrm{...}, \mathbf{...}, \textbf{...}, \operatorname{...}
    for _ in range(4):
        s_new = re.sub(r"\\(?:text|mathrm|mathbf|textbf|mathit|mathsf|operatorname|rm)\s*\{([^{}]*)\}", r"\1", s)
        if s_new == s:
            break
        s = s_new
    # Convert \frac{a}{b} -> (a)/(b) or a/b
    for _ in range(3):
        s_new = re.sub(r"\\frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}", r"(\1)/(\2)", s)
        if s_new == s:
            break
        s = s_new
    # Replace known LaTeX commands (longest first to avoid prefix collisions like \le vs \leq)
    for cmd in sorted(LATEX_SYMBOL_MAP.keys(), key=len, reverse=True):
        if cmd[1:].isalpha():
            s = re.sub(re.escape(cmd) + r"(?![A-Za-z])", LATEX_SYMBOL_MAP[cmd], s)
        else:
            s = s.replace(cmd, LATEX_SYMBOL_MAP[cmd])
    # Collapse excess spaces
    s = re.sub(r"[ \t]+", " ", s)
    return s.strip()


SUB_SUP_RE = re.compile(r"([_^])(?:\{([^{}]*)\}|([A-Za-z0-9]))")


def _add_math_runs(paragraph, latex_expr: str, font_size_pt: Optional[float] = None, bold: bool = False):
    """Render a LaTeX math expression as clean Microsoft YaHei runs with real Word subscript/superscript."""
    cleaned = _clean_latex_expr(latex_expr)
    pos = 0
    for m in SUB_SUP_RE.finditer(cleaned):
        if m.start() > pos:
            chunk = cleaned[pos:m.start()].replace("{", "").replace("}", "")
            _append_run(paragraph, chunk, font_size_pt=font_size_pt, bold=bold)
        kind = m.group(1)
        val = (m.group(2) if m.group(2) is not None else m.group(3)).replace("{", "").replace("}", "")
        _append_run(
            paragraph,
            val,
            font_size_pt=font_size_pt,
            bold=bold,
            subscript=(kind == "_"),
            superscript=(kind == "^"),
        )
        pos = m.end()
    if pos < len(cleaned):
        tail = cleaned[pos:].replace("{", "").replace("}", "")
        _append_run(paragraph, tail, font_size_pt=font_size_pt, bold=bold)


INLINE_TOKEN_RE = re.compile(
    r"(\$\$[^$]+\$\$|\$(?!\s)[^$\n]+?(?<!\s)\$|\\\([^\n]+?\\\)|\*\*\*[^*]+\*\*\*|\*\*[^*]+\*\*|__[^_]+__|\*[^*]+\*|_[^_]+_|`[^`]+`|\[([^\]]+)\]\(([^)]+)\))"
)


def _add_inline_runs(
    paragraph,
    text: str,
    font_size_pt: Optional[float] = None,
    force_bold: bool = False,
    force_italic: bool = False,
):
    pos = 0
    for m in INLINE_TOKEN_RE.finditer(text):
        if m.start() > pos:
            _append_run(paragraph, text[pos:m.start()], font_size_pt=font_size_pt, bold=force_bold, italic=force_italic)
        token = m.group(0)
        if token.startswith("$$") and token.endswith("$$"):
            _add_math_runs(paragraph, token[2:-2], font_size_pt=font_size_pt, bold=force_bold)
        elif token.startswith("$") and token.endswith("$"):
            _add_math_runs(paragraph, token[1:-1], font_size_pt=font_size_pt, bold=force_bold)
        elif token.startswith(r"\(") and token.endswith(r"\)"):
            _add_math_runs(paragraph, token[2:-2], font_size_pt=font_size_pt, bold=force_bold)
        elif token.startswith("***") and token.endswith("***"):
            _add_inline_runs(paragraph, token[3:-3], font_size_pt=font_size_pt, force_bold=True, force_italic=True)
        elif (token.startswith("**") and token.endswith("**")) or (token.startswith("__") and token.endswith("__")):
            _add_inline_runs(paragraph, token[2:-2], font_size_pt=font_size_pt, force_bold=True, force_italic=force_italic)
        elif (token.startswith("*") and token.endswith("*")) or (token.startswith("_") and token.endswith("_")):
            _add_inline_runs(paragraph, token[1:-1], font_size_pt=font_size_pt, force_bold=force_bold, force_italic=True)
        elif token.startswith("`") and token.endswith("`"):
            _append_run(paragraph, token[1:-1], font_size_pt=font_size_pt, bold=force_bold, italic=force_italic)
        elif token.startswith("["):
            label = m.group(2)
            _add_inline_runs(paragraph, label, font_size_pt=font_size_pt, force_bold=force_bold, force_italic=force_italic)
        pos = m.end()
    if pos < len(text):
        _append_run(paragraph, text[pos:], font_size_pt=font_size_pt, bold=force_bold, italic=force_italic)


def _append_run(
    paragraph,
    text: str,
    font_size_pt: Optional[float] = None,
    bold: bool = False,
    italic: bool = False,
    subscript: bool = False,
    superscript: bool = False,
):
    if not text:
        return
    r = paragraph.add_run(text)
    r.font.name = FONT_NAME
    if font_size_pt is not None:
        r.font.size = Pt(font_size_pt)
    if bold:
        r.bold = True
    if italic:
        r.italic = True
    if subscript:
        r.font.subscript = True
    if superscript:
        r.font.superscript = True
    _set_rfonts(r._r.get_or_add_rPr(), FONT_NAME)


TOC_HEADING_RE = re.compile(
    r"^\s*(?:#{1,6}\s+|\*\*)?(?:目录|目\s*录|索引|索\s*引|table\s+of\s+contents|contents|toc)\s*(?:\*\*)?\s*$",
    re.IGNORECASE,
)
TOC_MARKER_RE = re.compile(r"^\s*(?:\[toc\]|\[\[_toc_\]\]|<!--\s*toc\s*-->)\s*$", re.IGNORECASE)
TOC_END_COMMENT_RE = re.compile(r"^\s*<!--\s*/toc\s*-->\s*$", re.IGNORECASE)
TOC_ANCHOR_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+(?:\.\d+)*[.)、]?)\s+\[[^\]]+\]\(#[^)]+\)\s*$")
LIST_ITEM_RE = re.compile(r"^([ \t]*)(?:([-*+])|(\d+(?:\.\d+)*)([.)、]?))\s+(.*)$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
MD_IMAGE_LINE_RE = re.compile(r"^\s*!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)\s*$")


def _preprocess_toc(lines: List[str]) -> List[str]:
    out: List[str] = []
    i = 0
    n = len(lines)
    toc_inserted = False

    while i < n:
        line = lines[i]

        if TOC_MARKER_RE.match(line):
            if "<!--" in line.lower():
                i += 1
                while i < n and not TOC_END_COMMENT_RE.match(lines[i]):
                    i += 1
                if i < n:
                    i += 1
            else:
                i += 1
            if not toc_inserted:
                out.append("@@WORD_AUTO_TOC@@")
                toc_inserted = True
            continue

        if TOC_HEADING_RE.match(line):
            i += 1
            while i < n:
                nxt = lines[i]
                if not nxt.strip():
                    j = i + 1
                    while j < n and not lines[j].strip():
                        j += 1
                    if j < n and (LIST_ITEM_RE.match(lines[j]) or TOC_ANCHOR_ITEM_RE.match(lines[j])):
                        i += 1
                        continue
                    i += 1
                    break
                if LIST_ITEM_RE.match(nxt) or TOC_ANCHOR_ITEM_RE.match(nxt):
                    i += 1
                    continue
                break
            if not toc_inserted:
                out.append("@@WORD_AUTO_TOC@@")
                toc_inserted = True
            continue

        if TOC_ANCHOR_ITEM_RE.match(line):
            j = i
            while j < n and (TOC_ANCHOR_ITEM_RE.match(lines[j]) or not lines[j].strip()):
                j += 1
            anchor_count = sum(1 for k in range(i, j) if TOC_ANCHOR_ITEM_RE.match(lines[k]))
            if anchor_count >= 2:
                i = j
                if not toc_inserted:
                    out.append("@@WORD_AUTO_TOC@@")
                    toc_inserted = True
                continue

        out.append(line)
        i += 1

    return out


def _add_table(doc: Document, table_lines: List[str]):
    rows = []
    for idx, raw in enumerate(table_lines):
        stripped = raw.strip().strip("|")
        cells = [c.strip() for c in stripped.split("|")]
        if idx == 1 and all(re.match(r"^:?-{2,}:?$", c) for c in cells if c):
            continue
        rows.append(cells)

    if not rows:
        return
    num_cols = max(len(r) for r in rows)
    table = doc.add_table(rows=len(rows), cols=num_cols)
    table.style = "Table Grid"
    for r_idx, row_data in enumerate(rows):
        row_cells = table.rows[r_idx].cells
        for c_idx in range(num_cols):
            val = row_data[c_idx] if c_idx < len(row_data) else ""
            p = row_cells[c_idx].paragraphs[0]
            p.paragraph_format.space_before = Pt(2)
            p.paragraph_format.space_after = Pt(2)
            _add_inline_runs(p, val, font_size_pt=10.5, force_bold=(r_idx == 0))


def convert_markdown_to_docx(md_path: str, docx_path: str, include_toc: bool = True) -> str:
    """Convert a Markdown file to a formatted Word (.docx) file."""
    md_dir = os.path.dirname(os.path.abspath(md_path))
    with open(md_path, "r", encoding="utf-8", errors="ignore") as f:
        raw_md = f.read()

    raw_lines = raw_md.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines = _preprocess_toc(raw_lines)

    doc = Document()
    _configure_document_defaults(doc)
    abstract_id = _ensure_multilevel_abstract_num(doc)
    svg_counter = [0]

    current_num_id: Optional[int] = None
    indent_stack: List[int] = []
    in_code_block = False
    code_lang = ""
    code_lines: List[str] = []
    in_cover_page = "@@WORD_AUTO_TOC@@" in lines

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]

        # Fenced code block (including mermaid / svg vector diagrams)
        if line.strip().startswith("```"):
            if not in_code_block:
                in_code_block = True
                code_lang = line.strip()[3:].strip().lower()
                code_lines = []
                current_num_id = None
                indent_stack = []
            else:
                in_code_block = False
                block_body = "\n".join(code_lines)
                if code_lang == "mermaid":
                    rendered = _render_mermaid_to_svg(block_body)
                    if rendered:
                        svg_bytes, png_bytes, w_cm, h_cm = rendered
                        _embed_svg_vector(doc, svg_bytes, png_bytes, w_cm, h_cm, svg_counter)
                    else:
                        for cl in code_lines:
                            p = doc.add_paragraph()
                            p.paragraph_format.left_indent = Cm(0.74)
                            _append_run(p, cl, font_size_pt=9.5)
                elif code_lang == "svg" and "<svg" in block_body:
                    svg_text = block_body
                    if 'xmlns="http://www.w3.org/2000/svg"' not in svg_text:
                        svg_text = svg_text.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1)
                    px_w, px_h = _parse_svg_size(svg_text)
                    w_cm, h_cm = _fit_dimensions_cm(px_w, px_h, MAX_VECTOR_WIDTH_CM, MAX_VECTOR_HEIGHT_CM)
                    png_bytes = _render_svg_to_png_fallback(svg_text, px_w, px_h)
                    _embed_svg_vector(doc, svg_text.encode("utf-8"), png_bytes, w_cm, h_cm, svg_counter)
                else:
                    for cl in code_lines:
                        p = doc.add_paragraph()
                        p.paragraph_format.space_before = Pt(0)
                        p.paragraph_format.space_after = Pt(2)
                        p.paragraph_format.left_indent = Cm(0.74)
                        _append_run(p, cl, font_size_pt=9.5)
                code_lines = []
                code_lang = ""
            i += 1
            continue

        if in_code_block:
            code_lines.append(line)
            i += 1
            continue

        # TOC sentinel
        if line == "@@WORD_AUTO_TOC@@":
            was_cover = in_cover_page
            in_cover_page = False
            current_num_id = None
            indent_stack = []
            if include_toc:
                _add_word_toc(doc)
            elif was_cover and (len(doc.paragraphs) > 0 or len(doc.tables) > 0):
                # No TOC requested, but keep cover page separated from body
                doc.add_page_break()
            i += 1
            continue

        # Blank line
        if not line.strip():
            i += 1
            continue

        # Block display math: $$...$$ (single-line or multi-line) or \[...\]
        stripped_line = line.strip()
        if stripped_line.startswith("$$") or stripped_line.startswith(r"\["):
            # Preserve active list numbering if the display math is indented inside a list item
            if not (line.startswith(" ") or line.startswith("\t")):
                current_num_id = None
                indent_stack = []
            is_bracket = stripped_line.startswith(r"\[")
            end_delim = r"\]" if is_bracket else "$$"
            if len(stripped_line) > 4 and stripped_line.endswith(end_delim):
                math_expr = stripped_line[2:-2].strip()
                i += 1
            else:
                math_lines = [stripped_line[2:]]
                i += 1
                while i < n:
                    if end_delim in lines[i]:
                        before_end = lines[i].split(end_delim, 1)[0]
                        math_lines.append(before_end)
                        i += 1
                        break
                    math_lines.append(lines[i])
                    i += 1
                math_expr = " ".join(ml.strip() for ml in math_lines if ml.strip())
            p = doc.add_paragraph()
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            p.paragraph_format.space_before = Pt(6)
            p.paragraph_format.space_after = Pt(6)
            p.paragraph_format.first_line_indent = Cm(0)
            _add_math_runs(p, math_expr, font_size_pt=12)
            continue

        # Standalone Markdown image ![alt](src)
        im_match = MD_IMAGE_LINE_RE.match(line)
        if im_match:
            current_num_id = None
            indent_stack = []
            alt_text = im_match.group(1).strip()
            img_src = im_match.group(2).strip()
            ok = _embed_markdown_image(doc, img_src, md_dir, svg_counter)
            if ok and alt_text:
                cap = doc.add_paragraph()
                cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
                cap.paragraph_format.space_before = Pt(2)
                cap.paragraph_format.space_after = Pt(6)
                _append_run(cap, alt_text, font_size_pt=9.5)
            i += 1
            continue

        # Horizontal rule
        if re.match(r"^\s*(?:[-*_]\s*){3,}$", line):
            current_num_id = None
            indent_stack = []
            i += 1
            continue

        # Markdown Table
        if "|" in line and i + 1 < n and re.match(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$", lines[i + 1]):
            current_num_id = None
            indent_stack = []
            tbl_lines = [line]
            i += 1
            while i < n and "|" in lines[i] and lines[i].strip():
                tbl_lines.append(lines[i])
                i += 1
            _add_table(doc, tbl_lines)
            continue

        # Heading
        hm = HEADING_RE.match(line)
        if hm:
            current_num_id = None
            indent_stack = []
            level = min(len(hm.group(1)), 6)
            title_text = hm.group(2).strip()
            if in_cover_page:
                # Cover page titles: large & bold Normal paragraphs (NOT Heading styles, so excluded from Word TOC)
                cover_size = 22 if level == 1 else (18 if level == 2 else 15)
                p = doc.add_paragraph()
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                p.paragraph_format.space_before = Pt(14 if level == 1 else 10)
                p.paragraph_format.space_after = Pt(10)
                p.paragraph_format.first_line_indent = Cm(0)
                _add_inline_runs(p, title_text, font_size_pt=cover_size, force_bold=True)
            else:
                p = doc.add_heading(level=level)
                p.paragraph_format.space_before = Pt(10 if level <= 2 else 6)
                p.paragraph_format.space_after = Pt(4)
                _add_inline_runs(p, title_text, force_bold=True)
            i += 1
            continue

        # List item (bullet or numbered -> ALL converted to multilevel 1, 1.1, 1.1.1 auto-numbering)
        lm = LIST_ITEM_RE.match(line)
        if lm:
            indent_str = lm.group(1).replace("\t", "    ")
            indent_len = len(indent_str)
            num_prefix = lm.group(3)
            item_text = lm.group(5).strip()
            if not item_text:
                i += 1
                continue

            if current_num_id is None:
                current_num_id = _create_new_num_instance(doc, abstract_id)
                indent_stack = [indent_len]
                ilvl = 0
            else:
                if indent_len > indent_stack[-1]:
                    indent_stack.append(indent_len)
                    ilvl = len(indent_stack) - 1
                else:
                    while len(indent_stack) > 1 and indent_len < indent_stack[-1]:
                        indent_stack.pop()
                    ilvl = len(indent_stack) - 1

            if num_prefix and "." in num_prefix and indent_len == 0:
                ilvl = min(num_prefix.count("."), 8)

            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(2)
            p.paragraph_format.space_after = Pt(2)
            _apply_list_numbering(p, current_num_id, ilvl)
            _add_inline_runs(p, item_text, font_size_pt=12)
            _apply_anti_orphan_formatting(p, item_text, font_size_pt=12.0, has_leading_tab=True)
            i += 1
            continue

        # Blockquote
        if line.lstrip().startswith(">"):
            current_num_id = None
            indent_stack = []
            quote_text = re.sub(r"^\s*>\s?", "", line).strip()
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(3)
            p.paragraph_format.space_after = Pt(3)
            p.paragraph_format.first_line_indent = Cm(0)
            _append_run(p, "\t", font_size_pt=12)
            _add_inline_runs(p, quote_text, font_size_pt=12)
            _apply_anti_orphan_formatting(p, quote_text, font_size_pt=12.0, has_leading_tab=True)
            i += 1
            continue

        # Regular body paragraph: starts with a Tab character (\t) + anti-orphan check
        current_num_id = None
        indent_stack = []
        para_lines = [line.strip()]
        i += 1
        while (
            i < n
            and lines[i].strip()
            and not HEADING_RE.match(lines[i])
            and not LIST_ITEM_RE.match(lines[i])
            and not MD_IMAGE_LINE_RE.match(lines[i])
            and not lines[i].strip().startswith("```")
            and not lines[i].strip().startswith("$$")
            and not lines[i].strip().startswith(r"\[")
            and not lines[i].lstrip().startswith(">")
            and lines[i] != "@@WORD_AUTO_TOC@@"
            and not re.match(r"^\s*(?:[-*_]\s*){3,}$", lines[i])
        ):
            para_lines.append(lines[i].strip())
            i += 1

        full_para = " ".join(para_lines)
        p = doc.add_paragraph()
        if in_cover_page:
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            p.paragraph_format.space_before = Pt(6)
            p.paragraph_format.space_after = Pt(10)
            p.paragraph_format.first_line_indent = Cm(0)
            _add_inline_runs(p, full_para, font_size_pt=14)
        else:
            p.paragraph_format.space_before = Pt(3)
            p.paragraph_format.space_after = Pt(6)
            p.paragraph_format.line_spacing = 1.5
            p.paragraph_format.first_line_indent = Cm(0)
            _append_run(p, "\t", font_size_pt=12)
            _add_inline_runs(p, full_para, font_size_pt=12)
            _apply_anti_orphan_formatting(p, full_para, font_size_pt=12.0, has_leading_tab=True)

    os.makedirs(os.path.dirname(os.path.abspath(docx_path)), exist_ok=True)
    doc.save(docx_path)
    return docx_path
