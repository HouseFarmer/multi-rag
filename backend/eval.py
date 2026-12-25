"""RAG 评测脚本：量化召回率@K、MRR、端到端延迟（简历数字来源）

用法：在容器内运行
  docker compose exec backend python /app/eval.py
"""
import time

from app.access import AccessScope
from app.db import SessionLocal
from app.embedding import embed_query
from app.retrieval import hybrid_retrieve

# 评测集：问题 + 应该命中的文档关键词（人工构造）
EVAL_SET = [
    {"q": "什么是数据库性能优化", "must": ["关系数据库"]},
    {"q": "如何提升数据库查询效率", "must": ["关系数据库"]},
    {"q": "SpringBoot 有什么特点", "must": ["SpringBoot"]},
    {"q": "高校勤工助学管理系统", "must": ["可视化工作流"]},
    {"q": "关系数据库的优化策略", "must": ["关系数据库"]},
    {"q": "Web 应用开发框架", "must": ["SpringBoot"]},
]


def summarize(total: int, hit_at_5: int, mrr: float, latencies: list[float]) -> dict:
    """评测指标汇总。以"成功评测的样本数"为分母，避免全部失败时除零"""
    success = len(latencies)
    return {
        "total": total,
        "success": success,
        "failed": total - success,
        "hit_at_5": hit_at_5,
        "hit_rate": hit_at_5 / success if success else 0.0,
        "mrr": mrr / success if success else 0.0,
        "avg_latency": sum(latencies) / success if success else 0.0,
    }


def evaluate():
    db = SessionLocal()
    total = len(EVAL_SET)
    hit_at_5 = 0       # 召回率@5
    mrr = 0.0          # 平均倒数排名
    latencies = []

    print(f"{'问题':20s} {'命中文档':20s} {'排名':4s} {'耗时':6s}")
    print("-" * 60)

    for item in EVAL_SET:
        q = item["q"]
        t0 = time.time()
        try:
            qvec = embed_query(q)
            top = hybrid_retrieve(q, qvec, AccessScope(unrestricted=True))
            latency = time.time() - t0
            latencies.append(latency)

            # 在 top5 里找命中
            found_rank = None
            for i, c in enumerate(top[:5], start=1):
                fn = (c.get("filename") or "")
                if any(k in fn for k in item["must"]):
                    found_rank = i
                    break

            if found_rank:
                hit_at_5 += 1
                mrr += 1.0 / found_rank
                doc = top[found_rank - 1].get("filename", "")[:20]
                print(f"{q:20s} {doc:20s} #{found_rank:<4d} {latency:.2f}s")
            else:
                print(f"{q:20s} {'未命中':20s} -    {latency:.2f}s")
        except Exception as e:
            print(f"{q:20s} 错误: {e}")

    db.close()

    stats = summarize(total, hit_at_5, mrr, latencies)
    print("\n" + "=" * 60)
    print(f"评测样本数: {stats['total']}（成功 {stats['success']}，失败 {stats['failed']}）")
    if not stats["success"]:
        print("全部样本失败，指标无法计算（请检查 embedding / 检索服务）")
        print("=" * 60)
        return
    print(f"召回率@5:   {stats['hit_at_5']}/{stats['success']} = {stats['hit_rate']:.0%}")
    print(f"MRR:        {stats['mrr']:.3f}")
    print(f"平均延迟:   {stats['avg_latency']:.2f}s")
    print("=" * 60)


if __name__ == "__main__":
    evaluate()
