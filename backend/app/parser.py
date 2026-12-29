"""
文档解析抽象层（可插拔后端）。

支持三种后端（通过 .env 的 PARSER_BACKEND 切换）：
  - light   : 内置轻量实现（pypdf/pdfplumber/python-docx/openpyxl/python-pptx/OCR），默认
  - mineru  : MinerU（版面分析 + 表格结构还原 + 公式 OCR），适合复杂 PDF
  - docling : Docling（IBM，版面 + 表格 + 阅读顺序），适合企业文档

light 后端也覆盖多模态：
  - 图片（png/jpg/bmp/tif/webp）→ OCR 识别文字
  - 扫描件 PDF（页面无文本层）→ 渲染该页后 OCR 兜底
  - Excel / CSV / PDF 表格 / Word 表格 → 转成 Markdown 表格，保住行列结构（表格问答依赖这个）

统一输出 List[ParsedChunk]：{text, page_no, bbox}，page_no / bbox 用于前端 PDF 高亮定位。
MinerU / Docling 采用懒加载：仅在被选中时才 import，避免镜像装重依赖。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import List, Protocol

from .config import settings


# ---------- 统一输出结构 ----------

@dataclass
class ParsedChunk:
    text: str
    page_no: int | None = None
    bbox: str | None = None  # "x1,y1,x2,y2"


class BaseParser(Protocol):
    """解析器统一接口"""

    def parse(self, file_path: str) -> List[ParsedChunk]: ...


# ---------- 轻量后端（默认，零额外依赖） ----------

class LightParser:
    def parse(self, file_path: str) -> List[ParsedChunk]:
        ext = os.path.splitext(file_path)[1].lower()
        if ext == ".pdf":
            return _light_pdf(file_path)
        if ext == ".docx":
            return _light_docx(file_path)
        if ext in (".xlsx", ".xlsm"):
            return _light_xlsx(file_path)
        if ext == ".csv":
            return _light_csv(file_path)
        if ext == ".pptx":
            return _light_pptx(file_path)
        if ext in IMAGE_EXTENSIONS:
            return _light_image(file_path)
        if ext in (".txt", ".md"):
            with open(file_path, encoding="utf-8", errors="ignore") as f:
                return [ParsedChunk(text=f.read())]
        raise ValueError(f"[light] unsupported file type: {ext}")


# 图片格式：走 OCR 解析（扫描件、截图、拍照的表格都算这一类）
IMAGE_EXTENSIONS = frozenset(
    {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp"}
)

# 单表最多保留的行数：超大表整体塞进一个块会挤爆上下文，超出部分由后续切块兜住
_TABLE_MAX_ROWS = 200


def _cell(value) -> str:
    """单元格归一化：去换行、转义竖线，保证 Markdown 表格列数不串位"""
    text = "" if value is None else str(value)
    return " ".join(text.split()).replace("|", "\\|")


def _md_table(rows: list[list], max_rows: int = _TABLE_MAX_ROWS, title: str | None = None) -> str:
    """把二维数据渲染成 Markdown 表格。

    表格问答的效果几乎完全取决于行列结构有没有被保住：
    旧实现用 " | ".join 拼行，检索能命中，但模型看到的是一行行散字，
    "6061 铝合金的进给量"这类跨行查询答不准。
    """
    cleaned = [[_cell(c) for c in row] for row in (rows or [])[:max_rows]]
    cleaned = [r for r in cleaned if any(c for c in r)]
    if not cleaned:
        return ""

    width = max(len(r) for r in cleaned)
    cleaned = [r + [""] * (width - len(r)) for r in cleaned]

    header, body = cleaned[0], cleaned[1:]
    lines = []
    if title:
        lines.append(f"[表格: {title}]")
    lines.append("| " + " | ".join(header) + " |")
    lines.append("| " + " | ".join("---" for _ in range(width)) + " |")
    for r in body:
        lines.append("| " + " | ".join(r) + " |")
    return "\n".join(lines)


def _light_pdf(file_path: str) -> List[ParsedChunk]:
    """PDF：文本层优先，表格还原其次，扫描页用 OCR 兜底。"""
    import pdfplumber

    chunks: List[ParsedChunk] = []
    with pdfplumber.open(file_path) as pdf:
        for i, page in enumerate(pdf.pages, start=1):
            bbox = f"0,0,{page.width:.0f},{page.height:.0f}"
            text = page.extract_text() or ""

            # 表格结构还原：pdfplumber 的 extract_tables 对规则表格够用，
            # 复杂版面仍建议切到 docling / mineru 后端
            tables: list[str] = []
            if settings.pdf_table_extraction:
                try:
                    for t_idx, table in enumerate(page.extract_tables() or [], start=1):
                        md = _md_table(table, title=f"第{i}页 表{t_idx}")
                        if md:
                            tables.append(md)
                except Exception:  # noqa: BLE001 - 表格抽取失败不该让整页解析失败
                    tables = []

            parts = []
            if text.strip():
                parts.append(text)
            parts.extend(tables)

            if not parts and settings.ocr_enabled:
                # 没有文本层 = 扫描件/图片 PDF，渲染该页后 OCR
                from . import ocr

                if ocr.available():
                    ocr_text = ocr.ocr_pdf_page(file_path, i)
                    if ocr_text.strip():
                        parts.append(ocr_text)

            if not parts:
                continue
            chunks.append(ParsedChunk(text="\n\n".join(parts), page_no=i, bbox=bbox))
    return chunks


def _light_docx(file_path: str) -> List[ParsedChunk]:
    import docx

    d = docx.Document(file_path)
    chunks: List[ParsedChunk] = [ParsedChunk(text=p.text) for p in d.paragraphs if p.text.strip()]

    # Word 表格同样是"结构化数据"，按 Markdown 表格还原
    for t_idx, table in enumerate(d.tables, start=1):
        md = _md_table(
            [[cell.text for cell in row.cells] for row in table.rows],
            title=f"表{t_idx}",
        )
        if md:
            chunks.append(ParsedChunk(text=md))
    return chunks


def _light_xlsx(file_path: str) -> List[ParsedChunk]:
    from openpyxl import load_workbook

    wb = load_workbook(file_path, data_only=True)
    chunks: List[ParsedChunk] = []
    for ws in wb.worksheets:
        rows = [list(row) for row in ws.iter_rows(values_only=True)]
        md = _md_table(rows, title=f"Sheet: {ws.title}")
        if md:
            chunks.append(ParsedChunk(text=md))
    return chunks


def _light_csv(file_path: str) -> List[ParsedChunk]:
    import csv

    # utf-8-sig 兼容 Excel 导出的 BOM，gb18030 兜住国内常见的 GBK 文件
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            with open(file_path, encoding=encoding, newline="") as f:
                rows = [list(r) for r in csv.reader(f)]
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError("[light] CSV 编码无法识别（尝试过 utf-8-sig / gb18030）")

    md = _md_table(rows, title="CSV 表格")
    return [ParsedChunk(text=md)] if md else []


def _light_image(file_path: str) -> List[ParsedChunk]:
    """图片：OCR 识别文字。识别不到就返回空列表（由上层判定为解析失败）。"""
    from . import ocr

    text = ocr.ocr_image(file_path)
    if not text.strip():
        return []
    return [ParsedChunk(text=text, page_no=1)]


def _light_pptx(file_path: str) -> List[ParsedChunk]:
    from pptx import Presentation

    prs = Presentation(file_path)
    chunks: List[ParsedChunk] = []
    for i, slide in enumerate(prs.slides, start=1):
        texts = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                for para in shape.text_frame.paragraphs:
                    t = "".join(r.text for r in para.runs)
                    if t.strip():
                        texts.append(t)
            # 幻灯片里的表格：保住列结构，否则"哪一列是什么"在检索时就丢了
            if getattr(shape, "has_table", False):
                rows = [
                    [cell.text for cell in row.cells] for row in shape.table.rows
                ]
                md = _md_table(rows, title=f"第{i}页表格")
                if md:
                    texts.append(md)
        if texts:
            chunks.append(ParsedChunk(text="\n".join(texts), page_no=i))
    return chunks


# ---------- MinerU 后端（懒加载） ----------

class MinerUParser:
    """
    MinerU：面向复杂 PDF 的版面分析 + 表格结构还原 + 公式 OCR。
    安装：pip install magic-pdf  （或 mineru）
    仅 PDF 生效；其它格式回退到 LightParser。
    """

    def parse(self, file_path: str) -> List[ParsedChunk]:
        ext = os.path.splitext(file_path)[1].lower()
        if ext != ".pdf":
            return LightParser().parse(file_path)

        try:
            from magic_pdf.data.data_reader_writer import FileBasedDataReader
            from magic_pdf.data.dataset import PymuDocDataset
            from magic_pdf.model.doc_analyze_by_custom_model import doc_analyze
        except ImportError as e:
            raise RuntimeError(
                "MinerU 未安装。请先 `pip install magic-pdf`，或在 .env 中把 PARSER_BACKEND 改回 light。"
            ) from e

        reader = FileBasedDataReader(os.path.dirname(file_path))
        pdf_bytes = reader.read(file_path)
        ds = PymuDocDataset(pdf_bytes)
        # 版面分析（模型推理）
        ds = ds.apply(doc_analyze, ocr=True, lang="ch")
        # 输出按块组织，保留 page_no / bbox
        chunks: List[ParsedChunk] = []
        for block in ds.blocks or []:
            text = getattr(block, "text", None) or ""
            if not text.strip():
                continue
            page_no = getattr(block, "page_idx", None)
            bbox_obj = getattr(block, "bbox", None)
            bbox = None
            if bbox_obj is not None:
                bbox = ",".join(str(round(float(x))) for x in bbox_obj)
            chunks.append(ParsedChunk(text=text, page_no=page_no, bbox=bbox))
        return chunks or LightParser().parse(file_path)


# ---------- Docling 后端（懒加载） ----------

class DoclingParser:
    """
    Docling：IBM 开源，版面分析 + 表格结构还原 + 阅读顺序。
    安装：pip install docling
    支持 PDF / DOCX / PPTX / XLSX。
    """

    def parse(self, file_path: str) -> List[ParsedChunk]:
        try:
            from docling.document_converter import DocumentConverter, PdfFormatOption
            from docling.datamodel.base_models import InputFormat
            from docling.datamodel.pipeline_options import PdfPipelineOptions
        except ImportError as e:
            raise RuntimeError(
                "Docling 未安装。请先 `pip install docling`，或在 .env 中把 PARSER_BACKEND 改回 light。"
            ) from e

        pipeline_opts = PdfPipelineOptions()
        pipeline_opts.do_ocr = False  # 关闭 OCR（避免下载 RapidOCR 模型失败；文本型 PDF 不需要）
        pipeline_opts.do_table_structure = True

        converter = DocumentConverter(
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_opts),
            }
        )
        result = converter.convert(file_path)
        doc = result.document

        chunks: List[ParsedChunk] = []
        # 按版面块遍历，保留页码和 bbox（兼容不同 docling 版本）
        try:
            iterable = doc.iterate_items()
        except Exception:
            iterable = []

        for item in iterable:
            # iterate_items 有的版本返回 (item, level) 元组，有的直接返回 item
            it = item[0] if isinstance(item, tuple) else item
            text = getattr(it, "text", None)
            if text is None:
                text = getattr(it, "get_text", lambda: "")()
                if callable(text):
                    text = text()
            text = (text or "").strip()
            if not text:
                continue

            prov = getattr(it, "prov", None) or []
            page_no = None
            bbox = None
            if prov:
                p0 = prov[0]
                page_no = getattr(p0, "page_no", None) or getattr(p0, "page", None)
                bb = getattr(p0, "bbox", None)
                if bb is not None:
                    # bbox 可能是 BoundingBox 对象或 tuple
                    tup = getattr(bb, "as_tuple", None)
                    tup = tup() if callable(tup) else bb
                    try:
                        bbox = ",".join(str(round(float(x))) for x in tup)
                    except Exception:
                        bbox = None
            chunks.append(ParsedChunk(text=text, page_no=page_no, bbox=bbox))

        # 兜底：如果版面遍历拿不到文本，用导出的 markdown 全文
        if not chunks:
            md = getattr(doc, "export_to_markdown", None)
            if callable(md):
                try:
                    md_text = md()
                    if md_text and md_text.strip():
                        chunks.append(ParsedChunk(text=md_text))
                except Exception:
                    pass

        return chunks or LightParser().parse(file_path)


# ---------- 工厂：根据配置选择后端 ----------

def _get_parser() -> BaseParser:
    backend = (getattr(settings, "parser_backend", "light") or "light").lower()
    if backend == "mineru":
        return MinerUParser()
    if backend == "docling":
        return DoclingParser()
    return LightParser()


def parse_document(file_path: str) -> List[ParsedChunk]:
    return _get_parser().parse(file_path)


# ---------- 切块（与后端无关，统一做字符窗口切块） ----------

import re

# 一个"有效字符"计数：中文 / 英文字母 / 数字
_VALID_CHAR = re.compile(r"[\u4e00-\u9fa5A-Za-z0-9]")


def _is_junk(text: str, min_valid: int = 8) -> bool:
    """过滤垃圾碎片：有效字符太少（纯标点/代码符号/括号等）"""
    n = len(_VALID_CHAR.findall(text))
    return n < min_valid


def chunk_texts(
    parsed: List[ParsedChunk],
    chunk_size: int = 600,
    overlap: int = 100,
) -> List[ParsedChunk]:
    if chunk_size <= 0:
        raise ValueError(f"chunk_size 必须大于 0，当前为 {chunk_size}")
    # overlap 至少要能给滑动窗口留下 1 个字符的前进量，否则 start 不再增长会死循环
    overlap = max(0, min(overlap, chunk_size - 1))

    out: List[ParsedChunk] = []
    for pc in parsed:
        text = pc.text.strip()
        if not text:
            continue
        # 过滤纯符号碎片（如 ")" "}" "`" 等）
        if _is_junk(text):
            continue
        if len(text) <= chunk_size:
            out.append(pc)
            continue
        start = 0
        while start < len(text):
            end = min(start + chunk_size, len(text))
            seg = text[start:end]
            if not _is_junk(seg):
                out.append(
                    ParsedChunk(
                        text=seg,
                        page_no=pc.page_no,
                        bbox=pc.bbox,
                    )
                )
            # 已经取到尾部，直接结束，避免再补一个重复的尾巴块
            if end >= len(text):
                break
            start = end - overlap
    return out

