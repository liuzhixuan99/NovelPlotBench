"""Paired two-pass metrics. Scores are recomputed; ties count as half a win."""
from __future__ import annotations

import collections
import json
from pathlib import Path

from .paths import digest, read_json, read_jsonl, write_json, write_text
from .schema import DIMENSIONS


def sign(value: float) -> int:
    return (value > 0) - (value < 0)


def aggregate_pair(record: dict) -> dict:
    passes = record.get("passes", [])
    if len(passes) != 2 or [r.get("order") for r in passes] != ["AB", "BA"]:
        raise ValueError("Metrics require both independent AB and BA passes")
    models, humans, deltas = [], [], []
    contaminated = False
    for run in passes:
        ranking = run.get("ranking", [])
        if len(ranking) != 2 or {r.get("role") for r in ranking} != {"model", "human"}:
            raise ValueError("Each pass must have exactly model and human")
        scores_by_role = {}
        for item in ranking:
            scores, penalty = item.get("scores", {}), item.get("expression_penalty")
            if set(scores) != set(DIMENSIONS) or any(type(scores[k]) is not int or not 0 <= scores[k] <= cap for k, cap in DIMENSIONS.items()):
                raise ValueError("Invalid score in metrics input")
            if type(penalty) is not int or not -25 <= penalty <= 0 or type(item.get("contamination_flag")) is not bool:
                raise ValueError("Invalid penalty/contamination flag")
            value = max(0, sum(scores.values()) + penalty)
            if item.get("final_score") != value:
                raise ValueError("Final score disagrees with dimensions")
            scores_by_role[item["role"]] = value
            if item["role"] == "model":
                contaminated |= item["contamination_flag"]
        m, h = scores_by_role["model"], scores_by_role["human"]
        models.append(m)
        humans.append(h)
        deltas.append(m - h)
    delta = sum(deltas) / 2
    return {"model_score": sum(models) / 2, "human_score": sum(humans) / 2, "delta": delta,
            "win_credit": 1.0 if delta > 0 else 0.0 if delta < 0 else 0.5,
            "order_agreement": sign(deltas[0]) == sign(deltas[1]), "contamination": contaminated}


def aggregate(records: list[dict]) -> list[dict]:
    groups = collections.defaultdict(list)
    fields = ("run_id", "eval_id", "track", "provider", "model", "rounds", "reasoning_effort",
              "generation_summaries", "judge_backend", "judge_model", "judge_effort", "judge_summaries")
    seen = set()
    for record in records:
        key = tuple(record.get(k) for k in fields)
        identity = (key, record["sample_id"])
        if identity in seen:
            raise ValueError("Duplicate evaluation observation")
        seen.add(identity)
        groups[key].append((record, aggregate_pair(record)))
    rows = []
    for key, items in groups.items():
        n = len(items)
        def mean(field):
            return sum(pair[field] for _, pair in items) / n
        rows.append({**dict(zip(fields, key)), "n_samples": n,
                     "sample_set_sha256": digest("\n".join(sorted(r["sample_id"] for r, _ in items))),
                     "win_rate_vs_human": mean("win_credit"), "avg_delta_vs_human": mean("delta"),
                     "avg_model_score": mean("model_score"), "avg_human_score": mean("human_score"),
                     "order_agreement_rate": mean("order_agreement"), "contamination_rate": mean("contamination"),
                     "n_unreviewed_references": sum(not r.get("reference_human_reviewed", False) for r, _ in items)})
    return sorted(rows, key=lambda r: (-r["win_rate_vs_human"], -r["avg_delta_vs_human"], str(r["model"])))


def load_evaluations(path: Path) -> list[dict]:
    if path.is_dir():
        paths = sorted(path.rglob("*.json"))
        records = []
        for p in paths:
            if p.name in ("run_config.json", "eval_config.json") or "generations" in p.parts:
                continue
            value = read_json(p)
            if isinstance(value, dict) and "passes" in value:
                records.append(value)
        return records
    if path.suffix == ".jsonl":
        return read_jsonl(path)
    value = read_json(path)
    return value if isinstance(value, list) else [value]


def write_leaderboard(records: list[dict], out_dir: Path) -> list[dict]:
    rows = aggregate(records)
    write_json(out_dir / "leaderboard.json", {"schema_version": 1, "leaderboard": rows})
    md = ["# NovelPlotBench leaderboard", "", "同一 sample_set_sha256、赛道、摘要设置与裁判配置的结果才可直接比较。",
          "Human指原章忠实转换的匿名细纲；未人工核对的参考数量单列。比率取0–1，平局计半胜。", "",
          "| Run / Eval | Model | Track / rounds | n | Win Rate | Δ | Model score | Human score | Order agreement | Contamination | Unreviewed refs |",
          "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    def cell(value):
        return str(value).replace("|", "\\|").replace("\n", " ")
    for row in rows:
        md.append(f"| {cell(row['run_id'])}/{cell(row['eval_id'])} | {cell(row['model'])} | {cell(row['track'])}/{row['rounds']} | {row['n_samples']} | "
                  f"{row['win_rate_vs_human']:.3f} | {row['avg_delta_vs_human']:.2f} | {row['avg_model_score']:.2f} | "
                  f"{row['avg_human_score']:.2f} | {row['order_agreement_rate']:.3f} | {row['contamination_rate']:.3f} | {row['n_unreviewed_references']} |")
    write_text(out_dir / "leaderboard.md", "\n".join(md) + "\n")
    return rows
