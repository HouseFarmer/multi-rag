"""知识图谱：LLM 结构化抽取三元组 + 实体扩展检索 + 图谱可视化数据"""
import json
import re

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .llm import _client
from .config import settings
from .models import Document, KGEdge

# LLM 三元组抽取 Prompt：要求输出严格 JSON
_EXTRACT_PROMPT = """从下面文本中抽取实体关系三元组。要求：
1. 抽取所有有意义的实体关系：技术、框架、系统、人物、机构、概念、方法、数据等之间的关系
2. 主体和客体都是具体实体（如：SpringBoot、MySQL、张峰、关系数据库、可视化工作流等），不要代词
3. 关系用动词：属于、支持、负责、包含、基于、提出、应用、优化、管理、实现、用于、集成、依赖、提升、降低等
4. 尽量多抽，每个有意义的关系都抽出来，最多 10 个
5. 只输出 JSON 数组，格式：[{"subject": "实体", "relation": "关系", "object": "实体"}]
6. 如果文本是单词表/列表/无实体关系，才输出 []

文本：
{text}

输出JSON数组："""


def extract_triples_llm(text: str) -> list[tuple[str, str, str]]:
    """用 LLM 从文本抽取三元组，失败/为空时回退到规则抽取"""
    triples = []
    try:
        resp = _client.chat.completions.create(
            model=settings.llm_model,
            messages=[{"role": "user", "content": _EXTRACT_PROMPT.format(text=text[:2000])}],
            temperature=0.0,
            max_tokens=800,
        )
        content = resp.choices[0].message.content.strip()
        # 提取 JSON 数组（模型可能包了 ```json ... ```）
        m = re.search(r"\[.*\]", content, re.DOTALL)
        if m:
            data = json.loads(m.group(0))
            for item in data:
                if isinstance(item, dict):
                    s = str(item.get("subject", "")).strip()
                    r = str(item.get("relation", "")).strip()
                    o = str(item.get("object", "")).strip()
                    if s and r and o and len(s) <= 40 and len(o) <= 40:
                        triples.append((s, r, o))
    except Exception:
        pass

    # LLM 失败/抽不到 → 回退规则抽取
    if not triples:
        triples = _extract_triples_rule(text)
    # 去重
    seen = set()
    out = []
    for t in triples:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out[:10]


# ---- 规则抽取（兜底） ----
_RELATION_VERBS = [
    "属于", "包含", "支持", "负责", "审批", "归", "位于", "发布",
    "批准", "管辖", "适用", "针对", "要求", "规定", "称为", "是",
]
_PATTERN_SVO = re.compile(
    r"([\u4e00-\u9fa5A-Za-z0-9]{2,12}?)"
    r"(" + "|".join(_RELATION_VERBS) + r")"
    r"([\u4e00-\u9fa5A-Za-z0-9]{2,20}?)[，,。；;的、\s]"
)


def _extract_triples_rule(text: str) -> list[tuple[str, str, str]]:
    triples = []
    for m in _PATTERN_SVO.finditer(text):
        subj, rel, obj = m.group(1).strip(), m.group(2), m.group(3).strip()
        if len(subj) < 2 or len(obj) < 2:
            continue
        triples.append((subj, rel, obj))
    return triples


def save_triples(db: Session, doc_id: str, text: str):
    """把文本抽到的三元组入库（LLM 抽取）"""
    # 太短的文本不值得抽
    if len(text.strip()) < 30:
        return
    for subj, rel, obj in extract_triples_llm(text):
        edge = KGEdge(doc_id=doc_id, subject=subj, relation=rel, obj=obj)
        db.add(edge)


def expand_entities(db: Session, question: str) -> list[str]:
    """问题里若命中某个主体/客体，返回关联文档 id 列表"""
    entities = set(re.findall(r"[\u4e00-\u9fa5A-Za-z0-9]{2,12}", question))
    if not entities:
        return []
    rows = db.scalars(
        select(KGEdge).where(or_(KGEdge.subject.in_(entities), KGEdge.obj.in_(entities)))
    ).all()
    return [str(r.doc_id) for r in rows]


def build_graph(db: Session, doc_ids: list | None = None, limit: int = 500) -> dict:
    """返回图谱可视化所需的 nodes / edges / doc_titles（唯一的组装实现）

    doc_ids 为 None 表示不限制文档（admin）；传空列表表示没有任何可见文档。
    """
    q = select(KGEdge)
    if doc_ids is not None:
        if not doc_ids:
            return {"nodes": [], "edges": [], "doc_titles": {}}
        q = q.where(KGEdge.doc_id.in_(doc_ids))
    edges = db.scalars(q.limit(limit)).all()

    if not edges:
        return {"nodes": [], "edges": [], "doc_titles": {}}

    # 聚合：相同 (subject, relation, object) 算权重
    agg: dict[tuple, dict] = {}
    for e in edges:
        key = (e.subject, e.relation, e.obj)
        agg[key] = agg.get(key, 0) + 1

    # 节点集合 + 度（连接数）
    nodes: dict[str, dict] = {}
    out_edges = []
    for (s, r, o), weight in agg.items():
        for name in (s, o):
            if name not in nodes:
                nodes[name] = {"id": name, "label": name, "degree": 0}
        nodes[s]["degree"] += 1
        nodes[o]["degree"] += 1
        out_edges.append({"source": s, "target": o, "relation": r, "weight": weight})

    # 关联文档名：一次批量查询，避免逐条 db.get 造成的 N+1
    used_doc_ids = {e.doc_id for e in edges}
    rows = db.scalars(select(Document).where(Document.id.in_(used_doc_ids))).all()
    doc_titles = {str(d.id): d.filename for d in rows}

    return {
        "nodes": list(nodes.values()),
        "edges": out_edges,
        "doc_titles": doc_titles,
    }


def get_entities_for_question(db: Session, question: str, top_n: int = 8) -> list[dict]:
    """问答时：找出与问题相关的实体节点（用于前端展示'答案涉及哪些实体'）"""
    tokens = set(re.findall(r"[\u4e00-\u9fa5A-Za-z0-9]{2,12}", question))
    if not tokens:
        return []
    rows = db.scalars(
        select(KGEdge).where(or_(KGEdge.subject.in_(tokens), KGEdge.obj.in_(tokens))).limit(30)
    ).all()
    nodes = {}
    for e in rows:
        for name in (e.subject, e.obj):
            if name in tokens or any(t in name for t in tokens):
                nodes.setdefault(name, {"id": name, "label": name, "relation": e.relation, "neighbor": e.obj if e.subject == name else e.subject})
    return list(nodes.values())[:top_n]
