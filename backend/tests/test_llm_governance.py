"""LLM / Embedding 治理：上下文截断、token 与耗时指标、失败降级、兼容回退。"""
import uuid
from types import SimpleNamespace

import httpx
import pytest
from openai import BadRequestError
from prometheus_client import generate_latest

from app import embedding, llm
from app.api import qa


def _metric(name: str, **labels) -> float:
    text = generate_latest().decode()
    for line in text.splitlines():
        if not labels:
            # 无 label 的指标行形如 "embedding_tokens_total 7.0"
            if line.startswith(name + " "):
                return float(line.rsplit(" ", 1)[1])
            continue
        if not line.startswith(name + "{"):
            continue
        if all(f'{k}="{v}"' in line for k, v in labels.items()):
            return float(line.rsplit(" ", 1)[1])
    return 0.0


def _usage_chunk(prompt=10, completion=5):
    return SimpleNamespace(
        choices=[],
        usage=SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion),
    )


def _text_chunk(text):
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(content=text))], usage=None
    )


def _bad_request() -> BadRequestError:
    request = httpx.Request("POST", "http://llm.local/chat/completions")
    response = httpx.Response(400, request=request)
    return BadRequestError("stream_options is not supported", response=response, body=None)


class _FakeCompletions:
    def __init__(self, chunks=(), errors=()):
        self.chunks = list(chunks)
        self.errors = list(errors)
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.errors:
            raise self.errors.pop(0)
        return iter(self.chunks)


@pytest.fixture
def fake_llm(monkeypatch):
    fake = _FakeCompletions()
    monkeypatch.setattr(
        llm, "_client", SimpleNamespace(chat=SimpleNamespace(completions=fake))
    )
    monkeypatch.setattr(llm, "_usage_supported", True)
    return fake


CANDIDATES = [
    {"filename": "制度.pdf", "content": "内容" * 10, "page_no": 1},
]


# ---------- 上下文截断 ----------

def test_build_context_truncates_long_candidates():
    candidates = [
        {"filename": f"f{i}.pdf", "content": "x" * 100, "page_no": i} for i in range(50)
    ]

    ctx = llm.build_context(candidates, max_chars=500)

    assert len(ctx) <= 700  # 按条截断，最多超出一条的余量
    assert ctx.count("来源") < len(candidates)


def test_build_context_keeps_citation_numbers():
    ctx = llm.build_context(CANDIDATES, max_chars=10000)
    assert ctx.startswith("[1] 来源: 制度.pdf，第1页")


# ---------- 流式调用与用量 ----------

def test_answer_stream_yields_tokens_and_counts_usage(fake_llm):
    fake_llm.chunks = [_text_chunk("你"), _text_chunk("好"), _usage_chunk(10, 5)]
    before_prompt = _metric("llm_tokens_total", kind="prompt")

    out = "".join(llm.answer_stream("问题", CANDIDATES))

    assert out == "你好"
    assert _metric("llm_tokens_total", kind="prompt") >= before_prompt + 10
    assert _metric("llm_tokens_total", kind="completion") >= 5
    assert _metric("llm_latency_seconds_count") >= 1


def test_answer_stream_requests_usage_in_stream(fake_llm):
    fake_llm.chunks = []
    list(llm.answer_stream("问题", CANDIDATES))
    assert fake_llm.calls[0]["stream_options"] == {"include_usage": True}


def test_answer_stream_falls_back_without_stream_options(fake_llm):
    """OpenAI 兼容端点不支持 stream_options 时自动回退一次，而不是整条链路报错"""
    fake_llm.errors = [_bad_request()]
    fake_llm.chunks = [_text_chunk("ok")]

    out = "".join(llm.answer_stream("问题", CANDIDATES))

    assert out == "ok"
    assert "stream_options" not in fake_llm.calls[1]
    assert llm._usage_supported is False


def test_answer_stream_raises_and_counts_error(fake_llm):
    before = _metric("llm_calls_total", status="error")
    fake_llm.errors = [RuntimeError("LLM 网关 502")]

    with pytest.raises(RuntimeError, match="502"):
        list(llm.answer_stream("问题", CANDIDATES))

    assert _metric("llm_calls_total", status="error") >= before + 1


def test_llm_client_is_configured_with_timeout_and_retries():
    assert llm._client.max_retries == llm.settings.llm_max_retries
    assert embedding._client.max_retries == embedding.settings.embed_max_retries


# ---------- Embedding 治理 ----------

class _FakeEmbeddings:
    def __init__(self, texts=(), usage=7, error=None):
        self.texts = list(texts)
        self.usage = usage
        self.error = error

    def create(self, model, input):  # noqa: A002 - 与 SDK 参数名一致
        if self.error:
            raise self.error
        self.texts = list(input)
        data = [
            SimpleNamespace(index=i, embedding=[float(i)])
            for i in range(len(input))
        ]
        return SimpleNamespace(data=data, usage=SimpleNamespace(total_tokens=self.usage))


def test_embed_texts_counts_tokens(monkeypatch):
    fake = _FakeEmbeddings()
    monkeypatch.setattr(embedding, "_client", SimpleNamespace(embeddings=fake))
    before_tokens = _metric("embedding_tokens_total")
    before_ok = _metric("embedding_requests_total", status="ok")

    vectors = embedding.embed_texts(["a", "b"])

    assert vectors == [[0.0], [1.0]]
    assert _metric("embedding_tokens_total") >= before_tokens + 7
    assert _metric("embedding_requests_total", status="ok") >= before_ok + 1


def test_embed_texts_counts_failure(monkeypatch):
    fake = _FakeEmbeddings(error=RuntimeError("embedding 429"))
    monkeypatch.setattr(embedding, "_client", SimpleNamespace(embeddings=fake))
    before = _metric("embedding_requests_total", status="error")

    with pytest.raises(RuntimeError):
        embedding.embed_texts(["a"])

    assert _metric("embedding_requests_total", status="error") >= before + 1


# ---------- SSE 降级 ----------

class _FakeDB:
    def __init__(self, fail=False):
        self.commits = 0
        self.fail = fail

    def add(self, _obj):
        return None

    def commit(self):
        if self.fail:
            raise RuntimeError("db down")
        self.commits += 1


def _event():
    return SimpleNamespace(id=uuid.uuid4(), answer=None)


def test_sse_stream_emits_done_and_persists_answer(monkeypatch):
    monkeypatch.setattr(qa, "answer_stream", lambda q, c: iter(["回答"]))
    event, db = _event(), _FakeDB()

    out = "".join(qa._sse_answer("q", [], [], event, 0.42, db))

    assert "event: sources" in out
    assert "event: done" in out
    assert event.answer == "回答"
    assert db.commits == 1


def test_sse_stream_emits_error_event_when_llm_fails(monkeypatch):
    """回归：以前 LLM 报错会直接断流，前端只看到"请求失败"，也查不到 event_id"""
    def broken(_q, _c):
        yield "部分"
        raise RuntimeError("LLM 断开")

    monkeypatch.setattr(qa, "answer_stream", broken)
    event, db = _event(), _FakeDB()

    out = "".join(qa._sse_answer("q", [], [], event, 0.0, db))

    assert "event: error" in out
    assert "生成回答时出错" in out
    assert "event: done" not in out
    # 已经生成的部分要落库，避免审计里出现空白问答
    assert event.answer == "部分"
    assert db.commits == 1


def test_sse_stream_tolerates_persist_failure(monkeypatch):
    monkeypatch.setattr(qa, "answer_stream", lambda q, c: iter(["回答"]))
    event, db = _event(), _FakeDB(fail=True)

    out = "".join(qa._sse_answer("q", [], [], event, 0.0, db))

    # 落库失败不能打断已经流式输出的响应
    assert "event: done" in out
