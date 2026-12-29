"""多模态解析：表格结构化、CSV、图片 OCR、扫描件 PDF 兜底。

表格是 RAG 最容易被做坏的模态：旧实现把 Excel 拼成 "a | b | c" 的散行，
检索能命中但模型拿不到行列语义，"某材料的进给量是多少"这类跨行查询必然答不准。
"""
import os

import pytest

from app import ocr, parser
from app.config import settings


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.setattr(settings, "ocr_enabled", True)
    monkeypatch.setattr(settings, "pdf_table_extraction", True)
    yield


# ---------- 表格结构 ----------

def test_md_table_keeps_columns_and_escapes_pipe():
    md = parser._md_table([["材料", "转速|rpm"], ["6061", "6000"]], title="工艺参数")

    lines = md.splitlines()
    assert lines[0] == "[表格: 工艺参数]"
    assert lines[1] == "| 材料 | 转速\\|rpm |"
    assert lines[2].startswith("| --- |")
    assert lines[3] == "| 6061 | 6000 |"


def test_md_table_pads_ragged_rows():
    md = parser._md_table([["a", "b", "c"], ["1", "2"]])

    assert md.splitlines()[-1] == "| 1 | 2 |  |"


def test_md_table_returns_empty_for_blank_rows():
    assert parser._md_table([]) == ""
    assert parser._md_table([["", ""], [None, None]]) == ""


def test_xlsx_parsed_as_markdown_table(tmp_path):
    from openpyxl import Workbook

    path = tmp_path / "工艺参数.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "参数表"
    ws.append(["材料", "主轴转速", "进给量"])
    ws.append(["6061 铝合金", 6000, 1200])
    wb.save(path)

    chunks = parser.parse_document(str(path))

    assert len(chunks) == 1
    text = chunks[0].text
    assert "[表格: Sheet: 参数表]" in text
    assert "| 材料 | 主轴转速 | 进给量 |" in text
    assert "| 6061 铝合金 | 6000 | 1200 |" in text


def test_csv_parsed_as_markdown_table(tmp_path):
    path = tmp_path / "sales.csv"
    path.write_text("产品,季度,销售额\n星云A,2026Q1,1280000\n", encoding="utf-8")

    chunks = parser.parse_document(str(path))

    assert "| 产品 | 季度 | 销售额 |" in chunks[0].text
    assert "| 星云A | 2026Q1 | 1280000 |" in chunks[0].text


def test_csv_falls_back_to_gb18030(tmp_path):
    path = tmp_path / "gbk.csv"
    path.write_bytes("产品,销售额\n星云B,99\n".encode("gb18030"))

    chunks = parser.parse_document(str(path))

    assert "星云B" in chunks[0].text


def test_csv_title_does_not_leak_stored_filename(tmp_path):
    """表格标题不能带落盘文件名（uuid），否则同一份内容在不同副本里无法去重"""
    a = tmp_path / "aaaa.csv"
    b = tmp_path / "bbbb.csv"
    body = "产品,销售额\n星云C,100\n"
    a.write_text(body, encoding="utf-8")
    b.write_text(body, encoding="utf-8")

    assert parser.parse_document(str(a))[0].text == parser.parse_document(str(b))[0].text
    assert "aaaa" not in parser.parse_document(str(a))[0].text


def test_docx_table_is_preserved(tmp_path):
    import docx

    path = tmp_path / "制度.docx"
    d = docx.Document()
    d.add_paragraph("质量方针：一次做对。")
    table = d.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "工序"
    table.cell(0, 1).text = "CPK 要求"
    table.cell(1, 0).text = "CNC 精加工"
    table.cell(1, 1).text = "≥1.33"
    d.save(path)

    chunks = parser.parse_document(str(path))

    text = "\n".join(c.text for c in chunks)
    assert "质量方针" in text
    assert "| 工序 | CPK 要求 |" in text
    assert "| CNC 精加工 | ≥1.33 |" in text


# ---------- 图片 OCR ----------

def test_image_routes_through_ocr(tmp_path, monkeypatch):
    path = tmp_path / "截图.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n")  # 内容不重要：OCR 被替换成桩
    monkeypatch.setattr(ocr, "ocr_image", lambda _p, _lang=None: "主轴转速 6000rpm")

    chunks = parser.parse_document(str(path))

    assert chunks[0].text == "主轴转速 6000rpm"
    assert chunks[0].page_no == 1


def test_image_without_text_returns_no_chunks(tmp_path, monkeypatch):
    path = tmp_path / "空白.jpg"
    path.write_bytes(b"fake")
    monkeypatch.setattr(ocr, "ocr_image", lambda _p, _lang=None: "")

    assert parser.parse_document(str(path)) == []


def test_ocr_language_alias_maps_chinese_pack():
    assert ocr._normalize_lang("ch+eng") == "chi_sim+eng"
    assert ocr._normalize_lang("EN") == "eng"


def test_ocr_available_is_boolean():
    assert isinstance(ocr.available(), bool)


# ---------- 扫描件 PDF ----------

def test_scanned_pdf_page_falls_back_to_ocr(tmp_path, monkeypatch):
    import fitz

    path = tmp_path / "扫描件.pdf"
    doc = fitz.open()
    doc.new_page()  # 空白页：没有文本层，模拟扫描件
    doc.save(path)
    doc.close()

    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "ocr_pdf_page", lambda _p, page_no, lang=None: f"第{page_no}页识别文字")

    chunks = parser.parse_document(str(path))

    assert chunks[0].page_no == 1
    assert "识别文字" in chunks[0].text
    assert chunks[0].bbox  # 保留整页 bbox，前端仍可定位


def test_scanned_pdf_skipped_when_ocr_disabled(tmp_path, monkeypatch):
    import fitz

    monkeypatch.setattr(settings, "ocr_enabled", False)
    path = tmp_path / "扫描件2.pdf"
    doc = fitz.open()
    doc.new_page()
    doc.save(path)
    doc.close()

    assert parser.parse_document(str(path)) == []


def test_unsupported_extension_raises(tmp_path):
    path = tmp_path / "a.exe"
    path.write_bytes(b"x")

    with pytest.raises(ValueError, match="unsupported file type"):
        parser.parse_document(str(path))


def test_chunk_texts_filters_symbol_only_fragments():
    chunks = parser.chunk_texts([parser.ParsedChunk(text="}}}{{{"), parser.ParsedChunk(text="有效的知识库内容")])

    assert [c.text for c in chunks] == ["有效的知识库内容"]


def test_image_extensions_include_common_formats():
    assert {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".webp"} <= set(parser.IMAGE_EXTENSIONS)
