"""切块边界测试：overlap 不小于 chunk_size 时不能死循环，切块参数启动期校验。"""
import pytest
from pydantic import ValidationError

from app.config import Settings, settings
from app.parser import ParsedChunk, chunk_texts


def _doc(text: str, page_no: int | None = 1, bbox: str | None = "0,0,100,100") -> list[ParsedChunk]:
    return [ParsedChunk(text=text, page_no=page_no, bbox=bbox)]


# ---------- chunk_texts ----------

def test_short_text_is_not_split():
    text = "短文本" * 10
    chunks = chunk_texts(_doc(text), chunk_size=600, overlap=100)
    assert len(chunks) == 1
    assert chunks[0].text == text


def test_long_text_is_split_with_overlap():
    text = "文档切块测试" * 100  # 600 字
    chunks = chunk_texts(_doc(text), chunk_size=200, overlap=50)

    assert len(chunks) > 1
    assert all(len(c.text) <= 200 for c in chunks)
    assert chunks[0].text == text[:200]
    # 相邻块保持 overlap 个字符的重叠
    for prev, nxt in zip(chunks, chunks[1:]):
        assert prev.text[-50:] == nxt.text[:50]
    # 覆盖到文末
    assert chunks[-1].text[-20:] == text[-20:]


def test_overlap_ge_chunk_size_terminates_and_advances():
    """回归：overlap >= chunk_size 时旧实现 start 不前进，会无限循环"""
    text = "内容" * 75  # 150 字
    chunks = chunk_texts(_doc(text), chunk_size=50, overlap=200)

    assert chunks, "至少应产出一块"
    assert all(len(c.text) <= 50 for c in chunks)
    assert chunks[-1].text == text[-50:]
    # 每块都必须前进至少 1 个字符，块数才可能收敛
    assert len(chunks) <= len(text)


def test_negative_overlap_behaves_like_zero():
    text = "重叠为负" * 50  # 200 字
    chunks = chunk_texts(_doc(text), chunk_size=100, overlap=-30)

    assert len(chunks) == 2
    assert chunks[0].text == text[:100]
    assert chunks[1].text == text[100:]


def test_no_duplicated_tail_chunk():
    """回归：旧实现取到尾部后还会再补一个重复的尾巴块"""
    text = "尾部重复检查" * 42  # 252 字
    chunks = chunk_texts(_doc(text), chunk_size=100, overlap=20)

    assert [len(c.text) for c in chunks] == [100, 100, 92]
    assert chunks[-1].text == text[160:]


def test_invalid_chunk_size_raises():
    for bad in (0, -1):
        with pytest.raises(ValueError):
            chunk_texts(_doc("内容" * 100), chunk_size=bad, overlap=10)


def test_chunks_keep_page_and_bbox():
    pieces = chunk_texts(_doc("页码保留" * 100, page_no=7, bbox="1,2,3,4"), chunk_size=100, overlap=10)
    assert len(pieces) > 1
    for piece in pieces:
        assert piece.page_no == 7
        assert piece.bbox == "1,2,3,4"


def test_junk_fragments_are_filtered():
    chunks = chunk_texts(_doc("!!!###$$$%%%"), chunk_size=600, overlap=100)
    assert chunks == []


# ---------- 配置校验 ----------

def test_default_settings_are_valid():
    assert 0 <= settings.chunk_overlap < settings.chunk_size


def test_settings_reject_overlap_not_less_than_chunk_size():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, chunk_size=100, chunk_overlap=100)


def test_settings_reject_non_positive_chunk_size():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, chunk_size=0, chunk_overlap=0)


def test_settings_accept_boundary_overlap():
    cfg = Settings(_env_file=None, chunk_size=100, chunk_overlap=99)
    assert cfg.chunk_overlap == 99
