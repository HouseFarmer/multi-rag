"""
文档解析抽象层（可插拔后端）。

支持三种后端（通过 .env 的 PARSER_BACKEND 切换）：
  - light   : 内置轻量实现（pypdf/pdfplumber/python-docx/openpyxl/python-pptx），默认，零额外依赖
  - mineru  : MinerU（版面分析 + 表格结构还原 + 公式 OCR），适合复杂 PDF
  - docling : Docling（IBM，版面 + 表格 + 阅读顺序），适合企业文档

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
        if ext in (".xlsx", ".xls"):
            return _light_xlsx(file_path)
        if ext == ".pptx":
            return _light_pptx(file_path)
        if ext in (".txt", ".md"):
            with open(file_path, encoding="utf-8", errors="ignore") as f:
                return [ParsedChunk(text=f.read())]
        raise ValueError(f"[light] unsupported file type: {ext}")


def _light_pdf(file_path: str) -> List[ParsedChunk]:
    import pdfplumber

    chunks: List[ParsedChunk] = []
    with pdfplumber.open(file_path) as pdf:
        for i, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""
            if not text.strip():
                continue
            bbox = f"0,0,{page.width:.0f},{page.height:.0f}"
            chunks.append(ParsedChunk(text=text, page_no=i, bbox=bbox))
    return chunks


def _light_docx(file_path: str) -> List[ParsedChunk]:
    import docx

    d = docx.Document(file_path)
    return [ParsedChunk(text=p.text) for p in d.paragraphs if p.text.strip()]


def _light_xlsx(file_path: str) -> List[ParsedChunk]:
    from openpyxl import load_workbook

    wb = load_workbook(file_path, data_only=True)
    chunks: List[ParsedChunk] = []
    for ws in wb.worksheets:
        rows = []
        for row in ws.iter_rows(values_only=True):
            line = " | ".join(str(c) if c is not None else "" for c in row)
            if line.strip(" |"):
                rows.append(line)
        if rows:
            chunks.append(ParsedChunk(text=f"[Sheet: {ws.title}]\n" + "\n".join(rows)))
    return chunks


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

