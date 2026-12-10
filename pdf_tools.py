#!/usr/bin/env python3
"""
PDF 转换与平衡算法压缩工具模块
- convert_word_to_pdf(input_path, output_pdf_path, compress=True): Word (.docx/.doc) -> PDF (+ 平衡压缩)
- compress_pdf_balanced(input_pdf_path, output_pdf_path): 平衡算法压缩 PDF (150 DPI 图片重采样 + 矢量文字保留 + 去重)
"""

import os
import io
import shutil
import subprocess
import tempfile
import uuid
from typing import Dict, Any


def _compress_via_ghostscript(input_pdf: str, output_pdf: str, timeout: int = 120) -> bool:
    """使用 Ghostscript 平衡档（/ebook, 150 DPI 图像 + 完整矢量文字）压缩 PDF。"""
    gs_bin = shutil.which("gs")
    if not gs_bin:
        return False

    cmd = [
        gs_bin,
        "-sDEVICE=pdfwrite",
        "-dCompatibilityLevel=1.5",
        "-dPDFSETTINGS=/ebook",
        "-dNOPAUSE",
        "-dQUIET",
        "-dBATCH",
        "-dDetectDuplicateImages=true",
        "-dCompressFonts=true",
        "-dSubsetFonts=true",
        "-dEmbedAllFonts=true",
        "-dDownsampleColorImages=true",
        "-dColorImageDownsampleType=/Bicubic",
        "-dColorImageResolution=150",
        "-dDownsampleGrayImages=true",
        "-dGrayImageDownsampleType=/Bicubic",
        "-dGrayImageResolution=150",
        "-dDownsampleMonoImages=true",
        "-dMonoImageDownsampleType=/Subsample",
        "-dMonoImageResolution=300",
        "-dAutoRotatePages=/None",
        f"-sOutputFile={output_pdf}",
        input_pdf,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return res.returncode == 0 and os.path.exists(output_pdf) and os.path.getsize(output_pdf) > 0


def _compress_via_pymupdf(input_pdf: str, output_pdf: str, max_dim: int = 1600, jpeg_quality: int = 75) -> bool:
    """使用 PyMuPDF + Pillow 进行平衡图像重采样与流压缩（Ghostscript 不可用时的兜底方案）。"""
    import fitz
    from PIL import Image

    doc = fitz.open(input_pdf)
    try:
        processed_xrefs = set()
        for page in doc:
            for img_info in page.get_images(full=True):
                xref = img_info[0]
                if xref in processed_xrefs:
                    continue
                processed_xrefs.add(xref)
                try:
                    base = doc.extract_image(xref)
                    if not base or not base.get("image"):
                        continue
                    img_bytes = base["image"]
                    if len(img_bytes) < 25 * 1024:
                        continue  # 小图标/印章跳过，保持清晰
                    im = Image.open(io.BytesIO(img_bytes))
                    if im.mode in ("RGBA", "LA", "P"):
                        bg = Image.new("RGB", im.size, (255, 255, 255))
                        if im.mode == "P":
                            im = im.convert("RGBA")
                        bg.paste(im, mask=im.split()[-1] if im.mode in ("RGBA", "LA") else None)
                        im = bg
                    elif im.mode != "RGB":
                        im = im.convert("RGB")

                    w, h = im.size
                    if max(w, h) > max_dim:
                        scale = max_dim / float(max(w, h))
                        im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)

                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
                    new_bytes = buf.getvalue()
                    if len(new_bytes) < len(img_bytes) * 0.9:
                        doc.update_stream(xref, new_bytes)
                except Exception:
                    continue

        doc.save(output_pdf, garbage=4, deflate=True, clean=True)
        return os.path.exists(output_pdf) and os.path.getsize(output_pdf) > 0
    finally:
        doc.close()


def compress_pdf_balanced(input_pdf_path: str, output_pdf_path: str) -> Dict[str, Any]:
    """
    按平衡算法压缩 PDF：
    1. 优先 Ghostscript /ebook 平衡档（150 DPI 图片重采样 + 保留矢量文字与书签 + 去重）
    2. 降级 PyMuPDF + Pillow 平衡压缩
    3. 保证永不反向膨胀：若压缩后未明显变小，则保留原文件
    """
    if not os.path.exists(input_pdf_path):
        raise FileNotFoundError(f"输入 PDF 不存在: {input_pdf_path}")

    orig_size = os.path.getsize(input_pdf_path)
    tmp_dir = tempfile.mkdtemp(prefix="pdf_cmp_")
    try:
        gs_out = os.path.join(tmp_dir, "gs_out.pdf")
        fitz_out = os.path.join(tmp_dir, "fitz_out.pdf")

        best_path = None
        best_size = orig_size
        method = "原样保留（已高度压缩）"

        # 1) Ghostscript 平衡档
        try:
            if _compress_via_ghostscript(input_pdf_path, gs_out):
                sz = os.path.getsize(gs_out)
                if sz < best_size:
                    best_path = gs_out
                    best_size = sz
                    method = "Ghostscript 平衡算法 (150 DPI)"
        except Exception as e:
            print(f"[PDF Compress] Ghostscript warning: {e}")

        # 2) 若 GS 不可用或压缩率不足 5%，尝试 PyMuPDF 平衡压缩对比
        if best_path is None or best_size > orig_size * 0.95:
            try:
                if _compress_via_pymupdf(input_pdf_path, fitz_out):
                    sz = os.path.getsize(fitz_out)
                    if sz < best_size:
                        best_path = fitz_out
                        best_size = sz
                        method = "PyMuPDF 平衡算法"
            except Exception as e:
                print(f"[PDF Compress] PyMuPDF warning: {e}")

        os.makedirs(os.path.dirname(os.path.abspath(output_pdf_path)), exist_ok=True)
        if best_path and best_size < orig_size * 0.98:
            shutil.copy2(best_path, output_pdf_path)
            final_size = best_size
        else:
            if os.path.abspath(input_pdf_path) != os.path.abspath(output_pdf_path):
                shutil.copy2(input_pdf_path, output_pdf_path)
            final_size = orig_size
            method = "原样保留（已高度压缩）"

        saved_pct = round((1.0 - final_size / orig_size) * 100.0, 1) if orig_size > 0 else 0.0
        return {
            "ok": True,
            "output_path": output_pdf_path,
            "orig_size": orig_size,
            "new_size": final_size,
            "saved_pct": max(0.0, saved_pct),
            "method": method,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def convert_word_to_pdf(input_word_path: str, output_pdf_path: str, compress: bool = True) -> Dict[str, Any]:
    """
    将 Word (.docx / .doc) 转为 PDF，并默认按平衡算法压缩。
    """
    if not os.path.exists(input_word_path):
        raise FileNotFoundError(f"输入 Word 文件不存在: {input_word_path}")

    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        raise RuntimeError("未检测到 LibreOffice (soffice)，请先安装 libreoffice-writer。")

    tmp_dir = tempfile.mkdtemp(prefix="w2pdf_")
    lo_profile = os.path.join(tmp_dir, f"profile_{uuid.uuid4().hex[:8]}")
    try:
        cmd = [
            soffice,
            "--headless",
            "--nologo",
            "--nodefault",
            "--nofirststartwizard",
            f"-env:UserInstallation=file://{lo_profile}",
            "--convert-to",
            "pdf",
            "--outdir",
            tmp_dir,
            input_word_path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if res.returncode != 0:
            raise RuntimeError(f"LibreOffice 转换失败: {res.stderr.strip() or res.stdout.strip()}")

        # 查找生成的 PDF
        pdf_candidates = [
            os.path.join(tmp_dir, f) for f in os.listdir(tmp_dir) if f.lower().endswith(".pdf")
        ]
        if not pdf_candidates:
            raise RuntimeError("LibreOffice 未输出 PDF 文件")
        raw_pdf = pdf_candidates[0]
        raw_size = os.path.getsize(raw_pdf)

        os.makedirs(os.path.dirname(os.path.abspath(output_pdf_path)), exist_ok=True)
        if compress:
            cmp_res = compress_pdf_balanced(raw_pdf, output_pdf_path)
            cmp_res["raw_pdf_size"] = raw_size
            return cmp_res
        else:
            shutil.copy2(raw_pdf, output_pdf_path)
            return {
                "ok": True,
                "output_path": output_pdf_path,
                "orig_size": raw_size,
                "new_size": raw_size,
                "raw_pdf_size": raw_size,
                "saved_pct": 0.0,
                "method": "LibreOffice 原生导出",
            }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
