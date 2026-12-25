"""评测指标汇总：全部样本失败或空评测集时不能除零。"""
import importlib.util
from pathlib import Path

import pytest

_EVAL_PATH = Path(__file__).resolve().parents[1] / "eval.py"


@pytest.fixture(scope="module")
def eval_mod():
    spec = importlib.util.spec_from_file_location("multirag_eval", _EVAL_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_summarize_all_failed_does_not_divide_by_zero(eval_mod):
    """回归：全部样本失败时 sum(latencies)/len(latencies) 会抛 ZeroDivisionError"""
    stats = eval_mod.summarize(total=6, hit_at_5=0, mrr=0.0, latencies=[])

    assert stats["success"] == 0
    assert stats["failed"] == 6
    assert stats["hit_rate"] == 0.0
    assert stats["mrr"] == 0.0
    assert stats["avg_latency"] == 0.0


def test_summarize_uses_successful_samples_as_denominator(eval_mod):
    stats = eval_mod.summarize(total=6, hit_at_5=2, mrr=1.5, latencies=[0.5, 1.5, 2.0])

    assert stats["success"] == 3
    assert stats["failed"] == 3
    assert stats["hit_rate"] == pytest.approx(2 / 3)
    assert stats["mrr"] == pytest.approx(0.5)
    assert stats["avg_latency"] == pytest.approx(4.0 / 3)


def test_summarize_empty_eval_set(eval_mod):
    stats = eval_mod.summarize(total=0, hit_at_5=0, mrr=0.0, latencies=[])

    assert stats["total"] == 0
    assert stats["hit_rate"] == 0.0
