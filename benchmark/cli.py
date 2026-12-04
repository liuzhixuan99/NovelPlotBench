"""Unified CLI. Offline build commands never instantiate authenticated requests."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .builder import build_eval_split, build_full_pool, build_ref_outlines, build_summaries, load_samples
from .judge import evaluate
from .metrics import load_evaluations, write_leaderboard
from .paths import DEFAULT_PILOT, DEFAULT_SPLIT, PROJECT_ROOT, SECRETS, inside, writable
from .runners import run_track
from .sandbox import DEFAULT_IMAGE


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="NovelPlotBench: 中文长篇剧情生成评测框架（前缀沙盒隔离与正反序双盲评判）。")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="command", required=True)

    def command(name, description):
        p = sub.add_parser(name, help=description, description=description)
        p.add_argument("--data-dir", type=Path, default=PROJECT_ROOT / "data", help="工程内数据目录；默认 ./data")
        return p

    p = command("build-pool", "离线审计并构建全量N=50..K-1索引；拒绝test作者，输出目录必须不存在")
    source = p.add_mutually_exclusive_group()
    source.add_argument("--pilot-dir", type=Path, help="试点目录，仅读取审计通过的前文")
    source.add_argument("--raw-dir", type=Path, help="清洗后JSONL目录；必须提供白名单manifest")
    p.add_argument("--manifest", type=Path, help="JSON数组白名单；原始源file/book/author/genre；试点directory/genre")
    p.add_argument("--author-split", type=Path, default=DEFAULT_SPLIT, help="作者映射JSON；真实test名单不可被自定义映射覆盖")

    p = command("sample-split", "按题材×深度等额分层抽样，容量不足轮转补齐；固定种子")
    p.add_argument("--name", default="lite", help="冻结子集名（不含扩展名）")
    p.add_argument("--size", type=int, default=100, help="样本数量，不超过全池大小")
    p.add_argument("--seed", type=int, default=20261202, help="抽样随机种子")

    p = command("build-summaries", "调用gpt-6-luna生成逐章缓存及50章摘要卷；已有缓存只校验复用")
    p.add_argument("--book-id", action="append", help="可重复；省略时处理池中所有书")
    p.add_argument("--provider", choices=("openai", "vercel", "openrouter", "openai-compatible"), default="openai", help="API提供商")
    p.add_argument("--base-url", default=None, help="自定义API Base URL（openai-compatible必填，或设OPENAI_BASE_URL）")
    p.add_argument("--workers", type=int, default=1, help="单书内章节并发线程数（批量建库推荐 16-24）")

    def split_args(p):
        p.add_argument("--split", type=Path, default=Path("splits/lite.jsonl"), help="相对于data-dir的评测索引；全池用full_pool.jsonl")

    def provider_args(p, *, allow_codex: bool = False):
        base_choices = ("openai", "vercel", "openrouter", "openai-compatible")
        choices = (*base_choices, "codex-docker") if allow_codex else base_choices
        help_text = "API提供商或Codex Docker订阅后端" if allow_codex else "API提供商"
        p.add_argument("--provider", choices=choices, default="openai", help=help_text)
        p.add_argument("--base-url", default=None, help="自定义API Base URL（openai-compatible必填，或设OPENAI_BASE_URL）")
        p.add_argument("--model", required=True, help="提供商模型ID，例如gpt-6-astra、deepseek-chat或anthropic/claude-sonnet-4")
        p.add_argument("--reasoning-effort", default=None, choices=("none", "minimal", "low", "medium", "high", "xhigh"), help="可选思考预算")

    p = command("build-refs", "将隔离目标章忠实转换为1400–2000字匿名四节细纲；会调用API")
    split_args(p)
    provider_args(p, allow_codex=False)

    p = command("run-track", "运行Track A standard_summary或Track B open_agentic；会调用API")
    split_args(p)
    provider_args(p, allow_codex=True)
    p.add_argument("--track", required=True, choices=("standard_summary", "open_agentic"), help="双赛道独立报告")
    p.add_argument("--run-id", required=True, help="冻结生成配置的运行ID；相同配置支持断点复用")
    p.add_argument("--rounds", type=int, choices=(1, 2), default=1, help="Track B可选第二轮自查；A仅一轮")
    p.add_argument("--include-summaries", action="store_true", help="B额外开放截至N的摘要；A始终提供摘要")
    p.add_argument("--image", default=DEFAULT_IMAGE, help="Docker沙盒镜像")
    p.add_argument("--max-turns", type=int, default=8, help="每轮含工具调用的最大模型回合数，2–30")

    p = command("eval", "同场匿名正反序AB/BA独立盲评；支持API或Codex订阅Docker后端")
    split_args(p)
    p.add_argument("--run-id", required=True, help="已完成生成的运行ID")
    p.add_argument("--eval-id", default="pairwise", help="评测ID；重评须使用新ID，避免覆盖")
    p.add_argument("--judge-backend", choices=("openai", "vercel", "openrouter", "openai-compatible", "codex-docker"), default="openai", help="API裁判后端（配合无网络只读shell容器）或codex-docker订阅会话")
    p.add_argument("--base-url", default=None, help="自定义裁判API Base URL（openai-compatible必填，或设OPENAI_BASE_URL）")
    p.add_argument("--judge-model", default="gpt-6-astra", help="裁判模型，默认gpt-6-astra")
    p.add_argument("--reasoning-effort", default="high", choices=("none", "minimal", "low", "medium", "high", "xhigh"), help="裁判思考预算")
    p.add_argument("--seed", type=int, default=20261202, help="匿名初始顺序种子")
    p.add_argument("--include-summaries", action="store_true", help="允许裁判读取截至N的预制摘要，须全组统一")
    p.add_argument("--image", default=DEFAULT_IMAGE, help="Docker沙盒镜像")
    p.add_argument("--max-turns", type=int, default=8, help="API裁判工具回合上限，2–30")

    p = command("leaderboard", "离线聚合两序评分，写leaderboard.json与leaderboard.md")
    p.add_argument("--results", type=Path, help="工程内结果JSON/JSONL/目录；默认data-dir/runs")
    p.add_argument("--out-dir", type=Path, help="工程内输出目录，默认data-dir/reports")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = parser()
    args = ap.parse_args(argv)
    try:
        data = writable(args.data_dir)
        if args.command == "build-pool":
            rows = build_full_pool(data, author_split=args.author_split,
                                   pilot_dir=args.pilot_dir or (DEFAULT_PILOT if args.raw_dir is None else None),
                                   raw_dir=args.raw_dir, manifest=args.manifest)
            result = {"samples": len(rows)}
        elif args.command == "sample-split":
            result = {"samples": len(build_eval_split(data, name=args.name, size=args.size, seed=args.seed))}
        elif args.command == "build-summaries":
            book_ids = args.book_id or sorted({r.book_id for r in load_samples(data)})
            result = {"new_summaries": build_summaries(data, book_ids, provider=args.provider, workers=args.workers, base_url=args.base_url)}
        elif args.command == "leaderboard":
            result = {"rows": len(write_leaderboard(load_evaluations(writable(args.results or data / "runs")), writable(args.out_dir or data / "reports")))}
        else:
            samples = load_samples(data, inside(data, data / args.split))
            if not samples:
                raise ValueError("Selected split is empty")
            if args.command == "build-refs":
                result = {"new_references": build_ref_outlines(data, samples, provider=args.provider, model=args.model, effort=args.reasoning_effort, base_url=args.base_url)}
            elif args.command == "run-track":
                result = {"new_generations": run_track(data, samples, run_id=args.run_id, track=args.track,
                    model=args.model, provider=args.provider, effort=args.reasoning_effort, rounds=args.rounds,
                    include_summaries=args.include_summaries, image=args.image, max_turns=args.max_turns,
                    base_url=args.base_url)}
            else:
                result = {"evaluated": evaluate(data, samples, run_id=args.run_id, eval_id=args.eval_id,
                    backend=args.judge_backend, model=args.judge_model, effort=args.reasoning_effort, seed=args.seed,
                    include_summaries=args.include_summaries, image=args.image, max_turns=args.max_turns,
                    base_url=args.base_url)}
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
        message = str(exc)
        if any(secret in message for secret in SECRETS if secret):
            message = "Credential-sensitive error; details suppressed"
        print("error: " + message, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
