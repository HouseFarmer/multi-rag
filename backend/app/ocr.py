"""图片与扫描件的 OCR 封装（pytesseract 可选依赖）。

设计原则：
- OCR 属于"锦上添花"的能力，缺 tesseract 二进制时不应让整个服务起不来；
- 但**必须把原因说清楚**：这里抛出带安装命令的 RuntimeError，
  而不是让用户只看到"未解析出可用文本块"这种无从下手的结果。

依赖分两层：
- Python 层：pytesseract + pillow（在 requirements.txt 里）
- 系统层：tesseract-ocr 可执行文件 + 中文语言包（见 backend/Dockerfile 的 apt 安装）
"""
from __future__ import annotations

import shutil

from .config import settings

# 中文语言包在 tesseract 里叫 chi_sim，而 .env 里写 "ch" 更自然，这里做映射
_LANG_ALIASES = {
    "ch": "chi_sim",
    "chi": "chi_sim",
    "zh": "chi_sim",
    "chs": "chi_sim",
    "cht": "chi_tra",
    "en": "eng",
}

_INSTALL_HINT = (
    "OCR 不可用：请安装 tesseract-ocr（Debian/Ubuntu: "
    "`apt-get install -y tesseract-ocr tesseract-ocr-chi-sim`；"
    "macOS: `brew install tesseract tesseract-lang`），"
    "并在 .env 里把 OCR_ENABLED 设为 1。若暂不需要 OCR，可设 OCR_ENABLED=0。"
)


def _normalize_lang(lang: str | None) -> str:
    """把 .env 的语言写法（ch+eng）转成 tesseract 认识的语言名（chi_sim+eng）"""
    raw = (lang or settings.ocr_lang or "eng").strip()
    parts = [p.strip() for p in raw.replace(",", "+").split("+") if p.strip()]
    mapped = [_LANG_ALIASES.get(p.lower(), p) for p in parts]
    return "+".join(mapped) or "eng"


def available() -> bool:
    """OCR 是否真的可用：既要有 Python 包，也要能找到 tesseract 可执行文件"""
    try:
        import pytesseract  # noqa: F401
    except ImportError:
        return False
    if shutil.which("tesseract") is None:
        return False
    try:
        import pytesseract

        pytesseract.get_tesseract_version()
        return True
    except Exception:  # noqa: BLE001 - 版本探测失败即视为不可用
        return False


def ocr_image(file_path: str, lang: str | None = None) -> str:
    """识别单张图片中的文字，返回纯文本（识别不到返回空串）"""
    try:
        import pytesseract
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError(_INSTALL_HINT) from exc

    try:
        with Image.open(file_path) as img:
            # 统一转 RGB：RGBA/调色板/灰度图直接喂给 tesseract 会报错或识别率骤降
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            text = pytesseract.image_to_string(img, lang=_normalize_lang(lang))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"{_INSTALL_HINT}（原始错误：{exc}）") from exc

    return (text or "").strip()


def ocr_pdf_page(pdf_path: str, page_no: int, lang: str | None = None, dpi: int = 200) -> str:
    """把 PDF 的某一页渲染成位图后 OCR（用于扫描件 / 纯图片 PDF）

    page_no 从 1 开始，与 pdfplumber / fitz 的页码语义保持一致。
    """
    try:
        import fitz  # pymupdf
        import pytesseract
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError(_INSTALL_HINT) from exc

    try:
        with fitz.open(pdf_path) as doc:
            if page_no < 1 or page_no > doc.page_count:
                return ""
            pix = doc[page_no - 1].get_pixmap(dpi=dpi)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            text = pytesseract.image_to_string(img, lang=_normalize_lang(lang))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"{_INSTALL_HINT}（原始错误：{exc}）") from exc

    return (text or "").strip()
