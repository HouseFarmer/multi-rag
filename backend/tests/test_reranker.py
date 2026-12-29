"""精排：缺依赖不能静默降级、lexical 打分真实可用、指标能看到实际后端。

回归背景：旧实现把"模型没装"异常吞掉后沿用 RRF 顺序，README 写着 bge-reranker 精排，
实际从未精排过，且监控层完全看不出来。
"""
import pytest
from prometheus_client import generate_latest

from app import reranker
from app.config import settings


@pytest.fixture(autouse=True)
def _fresh_backend(monkeypatch):
    """每个用例都从干净的后端解析缓存开始，避免 auto 结果跨用例污染"""
    reranker.reset_cache()
    monkeypatch.setattr(settings, "rerank_backend", "auto")
    yield
    reranker.reset_cache()


def _metric(name: str, **labels) -> float:
    text = generate_latest().decode()
    for line in text.splitlines():
        if not line.startswith(name):
            continue
        if all(f'{k}="{v}"' in line for k, v in labels.items()):
            return float(line.rsplit(" ", 1)[1])
    return 0.0


def _candidates() -> list[dict]:
    return [
        {"chunk_id": "a", "content": "本文件说明财务报销流程与审批时限"},
        {
            "chunk_id": "b",
            "content": "CNC 加工 6061 铝合金的主轴转速 6000rpm、进给量 1200mm/min",
        },
        {"chunk_id": "c", "content": "员工入职需要提交身份证与学历证明"},
    ]


def _boom(*_args, **_kwargs):
    raise RuntimeError("sentence-transformers 未安装")


# ---------- 后端解析 ----------

def test_auto_falls_back_to_lexical_when_dependency_missing(monkeypatch):
    monkeypatch.setattr(reranker, "_has_cross_encoder", lambda: False)

    assert reranker.resolve_backend() == "lexical"


def test_auto_uses_cross_encoder_when_available(monkeypatch):
    monkeypatch.setattr(reranker, "_has_cross_encoder", lambda: True)

    assert reranker.resolve_backend() == "cross_encoder"


def test_explicit_off_backend_disables_rerank(monkeypatch):
    monkeypatch.setattr(settings, "rerank_backend", "off")
    items = _candidates()

    out = reranker.rerank("6061 进给量", items)

    # 不精排：顺序保持 RRF 原样，也不写 rerank_score
    assert [c["chunk_id"] for c in out] == ["a", "b", "c"]
    assert all("rerank_score" not in c for c in out)


# ---------- lexical 打分 ----------

def test_lexical_rerank_puts_relevant_chunk_first():
    out = reranker.rerank("6061 铝合金 进给量是多少", _candidates())

    assert out[0]["chunk_id"] == "b"
    assert 0 < out[0]["rerank_score"] <= 1
    assert out[0]["rerank_backend"] == "lexical"


def test_lexical_score_is_bounded_and_orders_by_overlap():
    question = "6061 铝合金 主轴转速"
    high = reranker.lexical_score(question, "6061 铝合金 主轴转速 6000rpm")
    low = reranker.lexical_score(question, "员工入职需要提交身份证与学历证明")

    assert 0 <= low < high <= 1


def test_lexical_score_handles_empty_input():
    assert reranker.lexical_score("", "内容") == 0.0
    assert reranker.lexical_score("问题", "") == 0.0


def test_lexical_rerank_counts_metric():
    before = _metric("rerank_calls_total", backend="lexical", status="ok")

    reranker.rerank("6061 进给量", _candidates())

    assert _metric("rerank_calls_total", backend="lexical", status="ok") >= before + 1


# ---------- cross-encoder 失败路径 ----------

def test_explicit_cross_encoder_raises_when_model_unavailable(monkeypatch):
    """显式要求真精排时必须报错：宁可失败，也不拿 RRF 顺序冒充精排分"""
    monkeypatch.setattr(settings, "rerank_backend", "cross_encoder")
    monkeypatch.setattr(reranker, "_load_model", _boom)

    with pytest.raises(RuntimeError, match="sentence-transformers"):
        reranker.rerank("问题", _candidates())


def test_auto_mode_falls_back_to_lexical_when_model_breaks(monkeypatch):
    monkeypatch.setattr(reranker, "resolve_backend", lambda: "cross_encoder")
    monkeypatch.setattr(reranker, "_load_model", _boom)
    before = _metric("rerank_calls_total", backend="cross_encoder", status="fallback")

    out = reranker.rerank("6061 进给量", _candidates())

    assert out[0]["rerank_backend"] == "lexical"
    assert _metric("rerank_calls_total", backend="cross_encoder", status="fallback") >= before + 1


def test_empty_candidates_short_circuits():
    assert reranker.rerank("问题", []) == []
