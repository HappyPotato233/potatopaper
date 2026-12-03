# 领域相关性打分单元测试：softmax 归一化 / 订阅方向匹配 / top3 与学科直标落库
import contextlib

import numpy as np
import pytest

from ai import domain_score
from app.models import Domain, Paper, PaperDomain


def test_softmax_rows_sum_to_one():
    """每篇论文各领域可能性之和为 100%"""
    probs = domain_score._softmax(np.array([[0.5, 0.3, 0.2]], dtype=np.float32), 0.1)
    assert np.allclose(probs.sum(axis=1), 1.0)


def test_pick_domain_id_matches_keyword_or_name():
    """订阅名称/关键词与领域词表重叠时命中对应领域；无重叠返回 None"""
    domains = [
        {"id": 1, "name": "检索增强生成", "keywords": '["RAG", "检索增强"]'},
        {"id": 2, "name": "安全与投毒", "keywords": ["poisoning", "投毒"]},
    ]
    assert domain_score._pick_domain_id("RAG 方向", ["检索增强"], domains) == 1
    assert domain_score._pick_domain_id("投毒防御", [], domains) == 2
    assert domain_score._pick_domain_id("毫不相干", ["xyz"], domains) is None


def test_ensure_seed_domains_idempotent(session):
    """种子领域重复写入不产生重复行"""
    domain_score.ensure_seed_domains(session)
    session.commit()
    domain_score.ensure_seed_domains(session)
    session.commit()
    assert session.query(Domain).count() == len(domain_score.SEED_DOMAINS)


def test_score_papers_writes_field_and_topic(session, monkeypatch):
    """arXiv 论文：学科直标 score=1.0，主题层按 softmax 取最高分写入"""
    from ai import vector_recall

    domain_score.ensure_seed_domains(session)
    paper = Paper(external_id="arxiv:2401.00001", source="arXiv", title="RAG with GraphRAG",
                  abstract="retrieval augmented generation", raw_meta={"primary_category": "cs.CL"})
    session.add(paper)
    session.commit()

    dim = len(domain_score.SEED_DOMAINS)

    class _FakeModel:
        def encode(self, texts, **kwargs):
            return np.eye(dim, dtype=np.float32)

    monkeypatch.setattr(vector_recall, "available", lambda: True)
    monkeypatch.setattr(vector_recall, "_get_model", lambda: _FakeModel())
    monkeypatch.setattr(vector_recall, "_lock", contextlib.nullcontext())
    # 论文向量固定指向第 0 个领域 → 该领域 softmax 概率接近 1
    monkeypatch.setattr(vector_recall, "_ensure_vectors",
                        lambda model, rows: np.tile(np.eye(dim, dtype=np.float32)[0],
                                                    (len(rows), 1)))

    domain_score.score_papers(session, [paper.id])
    session.commit()

    rows = session.query(PaperDomain).filter_by(paper_id=paper.id).all()
    field = [r for r in rows if r.method_version == domain_score.FIELD_METHOD_VERSION]
    topic = [r for r in rows if r.method_version == domain_score.METHOD_VERSION]
    assert len(field) == 1 and field[0].score == 1.0
    assert field[0].domain_id == session.query(Domain).filter_by(name="cs.CL").one().id
    # 概率同分时 rank 只保证最多 TOP_N 条；此处应恰好 1 条主题领域
    assert len(topic) == 1
    assert topic[0].rank == 1
    assert topic[0].score > 0.5
