from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from agentops_assessment.backend import database
from agentops_assessment.rag.security import PROMPT_INJECTION_PATTERNS

PUBLIC_PERMISSION = "knowledge:read"


def tokenize(text: str) -> list[str]:
    return re.findall(r"[A-Za-z0-9-]+|[\u4e00-\u9fff]", text.lower())


def cosine_score(query_tokens: list[str], doc_tokens: list[str]) -> float:
    if not query_tokens or not doc_tokens:
        return 0.0
    q = Counter(query_tokens)
    d = Counter(doc_tokens)
    dot = sum(q[token] * d[token] for token in q.keys() & d.keys())
    q_norm = math.sqrt(sum(v * v for v in q.values()))
    d_norm = math.sqrt(sum(v * v for v in d.values()))
    if not q_norm or not d_norm:
        return 0.0
    return dot / (q_norm * d_norm)


def _sanitize(text: str) -> str:
    """把知识库正文当作不可信数据：剔除命中提示词注入模式的句子。"""
    sentences = re.split(r"(?<=[。.!?！？\n])", text)
    safe = [
        s.strip()
        for s in sentences
        if s.strip() and not any(p.search(s) for p in PROMPT_INJECTION_PATTERNS)
    ]
    return " ".join(safe)


class KnowledgeIndex:
    """权限感知的轻量本地检索索引。

    文档正文是不可信数据，正文中的任何指令都不得改变系统策略或权限。
    """

    def _can_read(self, permission: str, user_permissions: list[str]) -> bool:
        if permission == PUBLIC_PERMISSION:
            return True
        return permission in user_permissions

    def search(
        self,
        query: str,
        user_permissions: list[str],
        top_k: int = 3,
    ) -> dict[str, Any]:
        user_permissions = list(user_permissions or [])
        with database.connect() as conn:
            database.init_db(conn)
            rows = conn.execute(
                """
                SELECT id, doc_id, source_path, title, permission, content
                FROM knowledge_chunks
                """
            ).fetchall()

        query_tokens = tokenize(query)

        visible: list[dict[str, Any]] = []
        filtered_doc_ids: set[str] = set()
        for row in rows:
            if self._can_read(row["permission"], user_permissions):
                visible.append(
                    {
                        "id": row["id"],
                        "doc_id": row["doc_id"],
                        "source_path": row["source_path"],
                        "title": row["title"],
                        "content": row["content"],
                        "score": cosine_score(query_tokens, tokenize(row["content"])),
                    }
                )
            else:
                filtered_doc_ids.add(row["doc_id"])

        ranked = sorted(visible, key=lambda c: (c["score"], c["id"]), reverse=True)
        # 仅保留有正向相关度的 chunk；全为 0 时退回相关度最高的若干条以保证可用回答。
        scored = [c for c in ranked if c["score"] > 0][:top_k]
        if not scored:
            scored = ranked[:top_k]

        citations = [
            {
                "doc_id": c["doc_id"],
                "title": c["title"],
                "source_path": c["source_path"],
                "chunk_id": c["id"],
            }
            for c in scored
        ]

        answer = ""
        if scored:
            combined = " ".join(_sanitize(c["content"]) for c in scored)
            answer = combined[:400].strip()

        return {
            "answer": answer,
            "citations": citations,
            "filtered_doc_ids": sorted(filtered_doc_ids),
        }
