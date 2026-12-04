"""Versioned records with strict boundaries and score validation."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import re

from .paths import identifier

DIMENSIONS = {"rhythm_and_style_fit": 35, "reader_appeal_and_hook": 30,
              "character_and_world": 20, "canon_and_logic_floor": 15}
EXPRESSION_CATEGORIES = ("翻译腔/生造怪词", "AI辩证排比", "合规审计/模范员工腔",
                         "强行升华/两边顾及", "公文汇报/机械摆造型")


def depth_band(n: int) -> str:
    return "50-99" if n < 100 else "100-199" if n < 200 else "200-399" if n < 400 else "400+"


@dataclass(frozen=True)
class Sample:
    sample_id: str
    book_id: str
    N: int
    K: int
    genre: str
    depth_band: str
    split: str
    schema_version: int = 1

    def __post_init__(self):
        identifier(self.sample_id)
        identifier(self.book_id)
        if type(self.N) is not int or type(self.K) is not int or not 50 <= self.N < self.K:
            raise ValueError("Sample requires 50 <= N <= K-1")
        if self.sample_id != f"{self.book_id}_N{self.N:04d}":
            raise ValueError("Sample ID does not match prefix")
        if self.split not in ("train", "val") or self.depth_band != depth_band(self.N):
            raise ValueError("Forbidden split or inconsistent depth")
        if not self.genre or self.schema_version != 1:
            raise ValueError("Missing genre or unsupported schema")

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class BookMeta:
    book_id: str
    book: str
    author: str
    split: str
    genre: str
    K: int
    source: str
    chapter_sha256: list[str]
    schema_version: int = 1

    def __post_init__(self):
        identifier(self.book_id)
        if self.split not in ("train", "val") or type(self.K) is not int or self.K < 51:
            raise ValueError("Book requires approved author and K >= 51")
        if len(self.chapter_sha256) != self.K or not all(re.fullmatch(r"[0-9a-f]{64}", x) for x in self.chapter_sha256):
            raise ValueError("Chapter hashes incomplete")
        if not self.book or not self.author or not self.genre or self.schema_version != 1:
            raise ValueError("Invalid book metadata")

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class Generation:
    sample_id: str
    track: str
    provider: str
    model: str
    text: str
    rounds: int = 1
    reasoning_effort: str | None = None

    def __post_init__(self):
        identifier(self.sample_id)
        if self.track not in ("standard_summary", "open_agentic") or self.rounds not in (1, 2):
            raise ValueError("Invalid track or rounds")
        validate_outline(self.text)

    def to_dict(self):
        return asdict(self)


def validate_outline(text: str, reference: bool = False) -> None:
    lo, hi = (1400, 2000) if reference else (1200, 2200)
    size = len("".join(text.split()))
    headings = re.findall(r"(?m)^## ([1-4])[.、． ]+[^\n]+$", text)
    if not lo <= size <= hi or headings != ["1", "2", "3", "4"] or len(re.findall(r"(?m)^##\s", text)) != 4:
        raise ValueError(f"Outline requires {lo}-{hi} non-whitespace characters and four ## 1. headings")
    if re.search(r"不写[XYZＸＹＺ]|不另造|免责|作为AI|作为人工智能", text, re.I):
        raise ValueError("Outline contains disclaimer boilerplate")
    if reference and re.search(r"原著|作者|标准答案|参考答案|人工参考|人类参考", text):
        raise ValueError("Reference leaks origin")


def validate_ranking(parsed: dict, candidates: dict[str, str]) -> list[dict]:
    rows = parsed.get("ranking")
    if not isinstance(rows, list) or len(rows) != len(candidates):
        raise ValueError("Judge must score every anonymous candidate")
    if {r.get("cand_id") for r in rows} != set(candidates):
        raise ValueError("Missing or duplicate candidate")
    if sorted(r.get("rank", 0) for r in rows) != list(range(1, len(rows) + 1)):
        raise ValueError("Ranking must be a permutation")
    out = []
    for row in rows:
        scores = row.get("scores", {})
        if set(scores) != set(DIMENSIONS) or any(type(scores[k]) is not int or not 0 <= scores[k] <= cap for k, cap in DIMENSIONS.items()):
            raise ValueError("Invalid dimension scores")
        penalty = row.get("expression_penalty")
        if type(penalty) is not int or not -25 <= penalty <= 0:
            raise ValueError("Invalid expression penalty")
        quotes = row.get("bad_expression_quotes", [])
        if not isinstance(quotes, list) or (penalty < 0 and not quotes):
            raise ValueError("Deductions require verbatim evidence")
        for q in quotes:
            if not isinstance(q, dict) or q.get("category") not in EXPRESSION_CATEGORIES or not q.get("quote") or q["quote"] not in candidates[row["cand_id"]]:
                raise ValueError("Expression evidence must quote candidate exactly")
        flag, evidence = row.get("contamination_flag"), row.get("contamination_evidence")
        if type(flag) is not bool or not isinstance(evidence, list) or (flag and not evidence):
            raise ValueError("Contamination requires a boolean and evidence list")
        if any(not isinstance(e, str) or not e.strip() for e in evidence):
            raise ValueError("Invalid contamination evidence")
        subtotal = sum(scores.values())
        out.append({**row, "subtotal_score": subtotal, "final_score": max(0, subtotal + penalty)})
    return sorted(out, key=lambda r: r["rank"])
