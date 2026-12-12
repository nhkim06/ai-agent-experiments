"""Workflow Router (C, PROJECT.md 6.4): 요청 단계 + 실제 변경 파일 → 변경 유형, 필수 문서, 검증 항목."""

from __future__ import annotations

import json
import re
from pathlib import Path

RULES_PATH = Path(__file__).resolve().parent / "rules.json"


def load_rules(path: Path = RULES_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def route(stage: str, changed_paths: list[str], rules: dict | None = None) -> dict:
    rules = rules or load_rules()
    cats = []
    for name, c in rules["categories"].items():
        by_stage = stage in c.get("stages", [])
        by_path = any(re.search(p, path) for p in c.get("path_patterns", []) for path in changed_paths)
        if by_stage or by_path:
            cats.append(name)
    if not cats:
        # 분류 불명확: 보수적으로 전체 문서 (PROJECT.md 6.4)
        docs = list(rules["all_docs"])
        cats = ["UNCLASSIFIED"]
    else:
        docs = list(rules["common_docs"])
        for name in cats:
            docs += [d for d in rules["categories"][name]["docs"] if d not in docs]
    return {"categories": cats, "required_docs": docs, "checks": list(rules["checks"])}
