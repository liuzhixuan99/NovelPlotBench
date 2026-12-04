"""Offline tests. All synthetic artifacts stay beneath NovelPlotBench/.test_tmp/."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from benchmark.api import Client, credential, resolve_base_url
from benchmark.builder import (build_eval_split, build_full_pool, build_ref_outlines, build_summaries,
                               load_book, load_policy, load_samples)
from benchmark.cli import main, parser
from benchmark.judge import anonymous_orders, judge_sample
from benchmark.metrics import aggregate, aggregate_pair, write_leaderboard
from benchmark.paths import DEFAULT_SPLIT, SECRETS, digest, read_json, read_jsonl, temporary_directory, writable, write_json, write_jsonl, write_text
from benchmark.quality import quality
from benchmark.runners import agent_loop, run_sample, run_track
from benchmark.sandbox import ReadOnlySandbox, codex_command, prefix_workspace
from benchmark.schema import DIMENSIONS, Generation, Sample, depth_band, validate_outline, validate_ranking


def outline(word="剧情", reference=False):
    return "\n\n".join(f"## {i}. 事件推进\n" + (word + "人物行动改变局势。") * 36 for i in range(1, 5))


def scored(role, total, rank=1, flag=False):
    remaining = total
    scores = {}
    for key, cap in DIMENSIONS.items():
        scores[key] = min(remaining, cap)
        remaining -= scores[key]
    return {"role": role, "cand_id": "CAND_01" if role == "model" else "CAND_02", "rank": rank,
            "scores": scores, "expression_penalty": 0, "final_score": total,
            "bad_expression_quotes": [], "contamination_flag": flag,
            "contamination_evidence": ["具体疑点"] if flag else []}


def evaluation(sid="s1", pairs=((90, 70), (80, 70)), flag=False):
    passes = []
    for order, (m, h) in zip(("AB", "BA"), pairs):
        passes.append({"order": order, "ranking": [scored("model", m, 1, flag), scored("human", h, 2)]})
    return {"sample_id": sid, "run_id": "demo", "eval_id": "pairwise", "model": "mock", "track": "standard_summary",
            "provider": "openai", "rounds": 1, "reasoning_effort": None, "judge_backend": "openai",
            "judge_model": "mock_judge", "judge_effort": "high", "passes": passes}


class BenchmarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        (ROOT / ".test_tmp").mkdir(exist_ok=True)

    def setUp(self):
        self.temp = temporary_directory(ROOT / ".test_tmp")
        self.base = self.temp.__enter__()
        self.raw = self.base / "source"
        self.raw.mkdir()
        self.policy = self.base / "authors.json"
        write_json(self.policy, {"author_to_split": {"合成甲": "train", "合成乙": "val", "禁止作者": "test"},
                                "groups": {"train": ["合成甲"], "val": ["合成乙"], "test": ["禁止作者"]}})
        self.manifest = self.base / "whitelist.json"
        self.data = self.base / "data"

    def tearDown(self):
        self.temp.__exit__(None, None, None)

    def source(self, book="合成书", author="合成甲", k=55, genre="仙侠", fail_at=None):
        path = self.raw / f"{book}—{author}.jsonl"
        rows = []
        for n in range(1, k + 1):
            rows.append({"book": book, "author": author, "chapter_type": "story", "chapter_number": n,
                         "title": f"第{n}章", "text": f"第{n}章独有正文标记。" + "人物走到河边，商议明天的行程。" * 45})
        if fail_at:
            rows[fail_at - 1]["chapter_number"] = fail_at + 1
        write_jsonl(path, rows)
        return {"file": path.name, "book": book, "author": author, "genre": genre}

    def build(self, entries=None):
        write_json(self.manifest, entries or [self.source()])
        return build_full_pool(self.data, raw_dir=self.raw, author_split=self.policy, manifest=self.manifest)

    def seed_summaries(self, book_id, k):
        meta = load_book(self.data, book_id)
        for n in range(1, k):
            write_json(self.data / "books" / book_id / "summaries/records" / f"{n:04d}.json",
                       {"chapter_number": n, "source_sha256": meta.chapter_sha256[n - 1], "summary": f"第{n}章摘要专属标记"})

    def test_full_pool_all_boundaries_and_hashes(self):
        rows = self.build()
        self.assertEqual([r["N"] for r in rows], list(range(50, 55)))
        book_id = rows[0]["book_id"]
        self.assertEqual(len(list((self.data / "books" / book_id / "chapters").glob("*.md"))), 54)
        self.assertFalse((self.data / "books" / book_id / "chapters/0055.md").exists())
        self.assertTrue((self.data / "private_targets" / book_id / "chapters/0055.md").exists())
        self.assertEqual(len(load_samples(self.data)), 5)

    def test_minimum_k_and_invalid_prefix(self):
        rows = self.build([self.source(k=51)])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["N"], 50)

    def test_insufficient_book_rejected_atomically(self):
        with self.assertRaises(ValueError):
            self.build([self.source(k=50)])
        self.assertFalse(self.data.exists())

    def test_continuity_failure_truncates_without_skipping(self):
        rows = self.build([self.source(k=60, fail_at=55)])
        self.assertEqual([r["N"] for r in rows], [50, 51, 52, 53])
        self.assertEqual(rows[0]["K"], 54)

    def test_quality_rules(self):
        self.assertFalse(quality("人物商量出发事宜。" * 80))
        self.assertIn("too_short", quality("短章"))
        self.assertIn("replacement_control_or_invalid_unicode", quality("好" * 1000 + "\ufffd" * 3))

    def test_sample_schema_rejects_bounds_and_path_traversal(self):
        for n, k in ((49, 60), (60, 60), (51, 50), (True, 70)):
            with self.subTest(n=n, k=k), self.assertRaises(ValueError):
                Sample(f"book_N{n:04d}", "book", n, k, "题材", depth_band(n), "train")
        with self.assertRaises(ValueError):
            Sample("../escape", "book", 50, 60, "题材", "50-99", "train")

    def test_test_author_blocked_before_source_open(self):
        entry = self.source(author="禁止作者")
        write_json(self.manifest, [entry])
        original = Path.open
        forbidden = self.raw / entry["file"]
        def guard(path, *args, **kwargs):
            if path == forbidden:
                self.fail("Test-author body was opened")
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", guard), self.assertRaisesRegex(ValueError, "before body read"):
            build_full_pool(self.data, raw_dir=self.raw, author_split=self.policy, manifest=self.manifest)

    def test_unknown_author_and_filename_lie_blocked(self):
        entry = self.source(author="未知作者")
        with self.assertRaises(ValueError):
            self.build([entry])
        entry["author"] = "合成甲"
        with self.assertRaisesRegex(ValueError, "filename"):
            self.build([entry])

    def test_canonical_test_cannot_be_reclassified(self):
        if not DEFAULT_SPLIT.exists():
            self.skipTest("Canonical author metadata unavailable")
        protected = next(a for a, s in read_json(DEFAULT_SPLIT)["author_to_split"].items() if s == "test")
        write_json(self.policy, {"author_to_split": {protected: "train"}})
        self.assertEqual(load_policy(self.policy)[protected], "test")

    def test_raw_whitelist_path_escape_rejected(self):
        entry = self.source()
        entry["file"] = "../" + entry["file"]
        with self.assertRaises(ValueError):
            self.build([entry])

    def test_pilot_reuse_and_test_metadata_skip(self):
        pilot = self.base / "pilot"
        allowed = pilot / "approved"
        contents = []
        for n in range(1, 54):
            text = f"# 第{n}章\n\n" + "人物在林中商量次日计划。" * 55
            contents.append(text)
            write_text(allowed / "chapters" / f"{n:04d}.md", text)
        write_json(allowed / "meta.json", {"book": "合成试点", "author": "合成乙", "split": "val", "N": 53,
                   "integrity": {"continuous": True, "chapter_sha256": [digest(t) for t in contents]}})
        write_json(pilot / "forbidden/meta.json", {"author": "禁止作者", "N": 100})
        original = Path.open
        def guard(path, *a, **kw):
            if "标准答案" in path.parts or ("forbidden" in path.parts and path.name != "meta.json"):
                self.fail("Forbidden target/test body opened")
            return original(path, *a, **kw)
        with patch.object(Path, "open", guard):
            rows = build_full_pool(self.data, pilot_dir=pilot, author_split=self.policy)
        self.assertEqual([r["N"] for r in rows], [50, 51, 52])

    def test_prefix_physical_answer_isolation(self):
        rows = self.build()
        sample = Sample(**rows[0])
        self.seed_summaries(sample.book_id, 55)
        write_text(self.data / "private_targets" / sample.book_id / "ref_outlines/0051.md", "私有参考泄露标记")
        # Deliberately inject future/extra artifacts into the master library. None can be copied.
        write_text(self.data / "books" / sample.book_id / "summaries/0001-9999.md", "未来摘要泄露标记")
        with prefix_workspace(self.data, sample, summaries=True) as folder:
            self.assertEqual(len(list((folder / "chapters").glob("*.md"))), 50)
            self.assertFalse((folder / "chapters/0051.md").exists())
            all_text = "\n".join(p.read_text(encoding="utf-8") for p in folder.rglob("*") if p.is_file())
            for secret in ("第51章独有正文标记", "第51章摘要专属标记", "私有参考泄露标记", "未来摘要泄露标记", "target_sha256"):
                self.assertNotIn(secret, all_text)
            self.assertEqual({p.name for p in folder.iterdir()}, {"chapters", "summaries", "meta.json"})
        self.assertFalse(folder.exists())

    def test_partial_summary_volume_is_rebuilt_to_n(self):
        rows = self.build([self.source(k=104)])
        sample = Sample(**rows[1])  # N=51, middle of 51..100 volume
        self.seed_summaries(sample.book_id, 104)
        with prefix_workspace(self.data, sample, summaries=True) as folder:
            self.assertTrue((folder / "summaries/0051-0051.md").exists())
            self.assertFalse((folder / "summaries/0051-0100.md").exists())

    def test_stale_chapter_and_summary_rejected(self):
        sample = Sample(**self.build()[0])
        self.seed_summaries(sample.book_id, 55)
        path = self.data / "books" / sample.book_id / "summaries/records/0001.json"
        rec = read_json(path)
        rec["source_sha256"] = "0" * 64
        write_json(path, rec)
        with self.assertRaises(ValueError):
            with prefix_workspace(self.data, sample, summaries=True):
                pass
        write_text(self.data / "books" / sample.book_id / "chapters/0001.md", "changed")
        with self.assertRaises(ValueError):
            with prefix_workspace(self.data, sample):
                pass

    def test_stratified_reproducibility_balance_and_frozen_split(self):
        self.build([self.source(k=210), self.source(book="乙书", author="合成乙", k=110, genre="都市")])
        a = build_eval_split(self.data, name="a", size=25, seed=42)
        b = build_eval_split(self.data, name="b", size=25, seed=42)
        c = build_eval_split(self.data, name="c", size=25, seed=99)
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        counts = read_json(self.data / "splits/a.meta.json")["counts"].values()
        self.assertLessEqual(max(counts) - min(counts), 1)
        with self.assertRaises(ValueError):
            build_eval_split(self.data, name="a", size=20, seed=42)
        with self.assertRaises(ValueError):
            build_eval_split(self.data, size=100000)

    def test_docker_commands_expose_only_snapshot(self):
        sample = Sample(**self.build()[0])
        with prefix_workspace(self.data, sample) as folder:
            cmd = ReadOnlySandbox(folder).start_command()
            joined = " ".join(cmd)
            self.assertIn("--network=none", cmd)
            self.assertIn("--read-only", cmd)
            self.assertIn("readonly", joined)
            self.assertNotIn(str(self.data.resolve()).replace("\\", "/"), joined)
            self.assertNotIn("private_targets", joined)
            codex = codex_command(folder, self.base / "auth", self.base / "out", "test", "mock", "high")
            self.assertIn("--ignore-user-config", codex)
            self.assertIn("--ephemeral", codex)
            self.assertNotIn("private_targets", " ".join(codex))

    def test_writes_outside_project_forbidden(self):
        with self.assertRaises(ValueError):
            writable(ROOT.parent / "do_not_create.txt")
        self.assertFalse((ROOT.parent / "do_not_create.txt").exists())

    def test_secret_output_rejected(self):
        marker = "synthetic-sensitive-marker-for-test"
        SECRETS.add(marker)
        try:
            with self.assertRaises(ValueError):
                write_text(self.base / "blocked.txt", marker)
            self.assertFalse((self.base / "blocked.txt").exists())
        finally:
            SECRETS.discard(marker)

    def test_summaries_luna_contract_and_cache(self):
        sample = Sample(**self.build([self.source(k=51)])[0])
        fake = Mock()
        fake.complete.return_value = "人物商议明日行程并决定先去河边确认道路。"
        self.assertEqual(build_summaries(self.data, [sample.book_id], client=fake), 50)
        self.assertEqual(fake.complete.call_count, 51)
        self.assertEqual(fake.complete.call_args.args[0], "gpt-6-luna")
        self.assertEqual(fake.complete.call_args.kwargs["effort"], "none")
        self.assertGreaterEqual(fake.complete.call_args.kwargs["max_output_tokens"], 800)
        self.assertNotIn("第1章独有正文标记", fake.complete.call_args.args[2])
        fake.reset_mock()
        self.assertEqual(build_summaries(self.data, [sample.book_id], client=fake), 0)
        fake.complete.assert_not_called()

    def test_api_responses_luna_enforces_none_and_800(self):
        client = Client()
        with patch.object(client, "post", return_value={"output": [{"type": "message", "content": [{"type": "output_text", "text": "摘要"}]}]}) as post:
            self.assertEqual(client.complete("gpt-6-luna", "s", "u", effort="high", max_output_tokens=10), "摘要")
            body = post.call_args.args[1]
            self.assertEqual(body["reasoning"], {"effort": "none"})
            self.assertEqual(body["max_output_tokens"], 800)

    def test_chat_providers_and_optional_reasoning(self):
        for provider in ("vercel", "openrouter"):
            client = Client(provider)
            response = {"choices": [{"message": {"content": "细纲"}, "finish_reason": "stop"}]}
            with patch.object(client, "post", return_value=response) as post:
                client.complete("mock/model", "s", "u")
                body = post.call_args.args[1]
                self.assertNotIn("reasoning", body)
                self.assertNotIn("reasoning_effort", body)
                client.complete("mock/model", "s", "u", effort="high")
                self.assertTrue("reasoning" in post.call_args.args[1] or "reasoning_effort" in post.call_args.args[1])

    def test_refs_anonymous_format_cache_and_no_body_leak_in_stage(self):
        sample = Sample(**self.build()[0])
        fake = Mock()
        fake.complete.return_value = outline()
        self.assertEqual(build_ref_outlines(self.data, [sample], client=fake), 1)
        self.assertIn("第51章独有正文标记", fake.complete.call_args.args[2])
        self.assertEqual(build_ref_outlines(self.data, [sample], client=fake), 0)
        with prefix_workspace(self.data, sample) as folder:
            self.assertFalse(any("ref_outlines" in p.parts for p in folder.rglob("*")))

    def test_outline_validation(self):
        validate_outline(outline())
        validate_outline(outline(), reference=True)
        for text in ("太短", outline().replace("## 4.", "## 3."), outline() + "\n不另造故事"):
            with self.assertRaises(ValueError):
                validate_outline(text)
        with self.assertRaises(ValueError):
            validate_outline(outline() + "原著", reference=True)

    def test_track_a_input_and_resume_config(self):
        samples = [Sample(**self.build()[0])]
        self.seed_summaries(samples[0].book_id, 55)
        fake = Mock()
        fake.complete.return_value = outline()
        opts = {"track": "standard_summary", "model": "mock", "provider": "openai", "client": fake}
        self.assertEqual(run_track(self.data, samples, run_id="demo", **opts), 1)
        prompt = fake.complete.call_args.args[2]
        for n in (48, 49, 50):
            self.assertIn(f"第{n}章独有正文标记", prompt)
        self.assertNotIn("第47章独有正文标记", prompt)
        self.assertNotIn("第51章", prompt)
        self.assertEqual(run_track(self.data, samples, run_id="demo", **opts), 0)
        with self.assertRaises(ValueError):
            run_track(self.data, samples, run_id="demo", **{**opts, "model": "other"})

    def test_agent_tool_loop_two_rounds_and_no_retrieval_rejection(self):
        client = Mock(provider="openai")
        client.tool_result.return_value = {"role": "tool", "content": "检索结果"}
        box = Mock(commands=1)
        box.exec.return_value = "检索结果"
        call = {"id": "t1", "name": "shell_exec", "arguments": '{"command":"cat chapters/0050.md"}'}
        client.turn.side_effect = [{"text": "", "calls": [call], "history": [], "usage": {}},
                                   {"text": outline(), "calls": [], "history": [], "usage": {}},
                                   {"text": outline("修订"), "calls": [], "history": [], "usage": {}}]
        text, trace = agent_loop(client, "mock", "system", "user", box, rounds=2)
        self.assertIn("修订", text)
        box.exec.assert_called_once_with("cat chapters/0050.md")
        self.assertEqual(len(trace), 4)
        client.turn.side_effect = None
        client.turn.return_value = {"text": outline(), "calls": [], "history": [], "usage": {}}
        with self.assertRaises(ValueError):
            agent_loop(client, "mock", "s", "u", Mock(commands=0))

    def test_anonymous_orders_swap_fresh_ids(self):
        orders = anonymous_orders("model text", "human text", seed=42)
        self.assertEqual([c["role"] for c in orders[0]], list(reversed([c["role"] for c in orders[1]])))
        self.assertEqual([c["cand_id"] for c in orders[0]], ["CAND_01", "CAND_02"])
        self.assertEqual([c["cand_id"] for c in orders[1]], ["CAND_01", "CAND_02"])

    def test_judge_runs_two_orders_and_unmasks_host_only(self):
        sample = Sample(**self.build()[0])
        fake = Mock()
        fake.complete.return_value = outline("参考情节")
        build_ref_outlines(self.data, [sample], client=fake)
        gen = Generation(sample.sample_id, "standard_summary", "openai", "hidden_model_name", outline("模型情节")).to_dict()
        gen["text_sha256"] = digest(gen["text"])
        def judge(folder, prompt, **kwargs):
            self.assertNotIn("hidden_model_name", prompt)
            self.assertNotIn("第51章独有正文标记", prompt)
            self.assertFalse((folder / "chapters/0051.md").exists())
            rows = [scored("model", 90, 1), scored("human", 80, 2)]
            for i, row in enumerate(rows, 1):
                row.pop("role")
                row["cand_id"] = f"CAND_{i:02d}"
            return json.dumps({"ranking": rows})
        with patch("benchmark.judge.run_codex", side_effect=judge) as backend:
            result = judge_sample(self.data, sample, gen, backend="codex-docker")
        self.assertEqual(backend.call_count, 2)
        self.assertEqual(aggregate_pair(result)["delta"], 0)
        self.assertFalse(aggregate_pair(result)["order_agreement"])

    def test_judge_validates_scores_and_verbatim_evidence(self):
        rows = [scored("model", 80, 1), scored("human", 70, 2)]
        for row in rows:
            row.pop("role")
        rows[0]["expression_penalty"] = -5
        with self.assertRaises(ValueError):
            validate_ranking({"ranking": rows}, {"CAND_01": "原句", "CAND_02": "其他"})
        rows[0]["bad_expression_quotes"] = [{"category": "AI辩证排比", "quote": "原句"}]
        valid = validate_ranking({"ranking": rows}, {"CAND_01": "原句", "CAND_02": "其他"})
        self.assertEqual(valid[0]["final_score"], 75)
        rows[0]["scores"]["rhythm_and_style_fit"] = 100
        with self.assertRaises(ValueError):
            validate_ranking({"ranking": rows}, {"CAND_01": "原句", "CAND_02": "其他"})

    def test_metrics_exact_values_ties_and_contamination(self):
        records = [evaluation("s1", ((90, 70), (80, 70)), True), evaluation("s2", ((60, 80), (80, 60)))]
        row = aggregate(records)[0]
        self.assertEqual(row["win_rate_vs_human"], .75)
        self.assertEqual(row["avg_delta_vs_human"], 7.5)
        self.assertEqual(row["avg_model_score"], 77.5)
        self.assertEqual(row["avg_human_score"], 70)
        self.assertEqual(row["order_agreement_rate"], .5)
        self.assertEqual(row["contamination_rate"], .5)
        self.assertEqual(aggregate_pair(evaluation(pairs=((70, 80), (60, 80))))["win_credit"], 0)
        self.assertTrue(aggregate_pair(evaluation(pairs=((70, 70), (80, 80))))["order_agreement"])

    def test_metrics_reject_duplicate_partial_and_fabricated_score(self):
        record = evaluation()
        with self.assertRaises(ValueError):
            aggregate([record, record])
        record["passes"].pop()
        with self.assertRaises(ValueError):
            aggregate([record])
        record = evaluation()
        record["passes"][0]["ranking"][0]["final_score"] = 99
        with self.assertRaises(ValueError):
            aggregate([record])

    def test_leaderboard_empty_and_formats(self):
        out = self.base / "reports"
        self.assertEqual(write_leaderboard([], out), [])
        rows = write_leaderboard([evaluation()], out)
        self.assertEqual(read_json(out / "leaderboard.json")["leaderboard"], rows)
        self.assertIn("Order agreement", (out / "leaderboard.md").read_text(encoding="utf-8"))

    def test_cli_all_help_and_offline_pipeline(self):
        for cmd in ([], ["build-pool"], ["sample-split"], ["build-summaries"], ["build-refs"], ["run-track"], ["eval"], ["leaderboard"]):
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as caught:
                main(cmd + ["--help"])
            self.assertEqual(caught.exception.code, 0)
        write_json(self.manifest, [self.source()])
        base = ["--data-dir", str(self.data)]
        with patch("urllib.request.urlopen", side_effect=AssertionError("Network forbidden in offline smoke")), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["build-pool", *base, "--raw-dir", str(self.raw), "--manifest", str(self.manifest), "--author-split", str(self.policy)]), 0)
            self.assertEqual(main(["sample-split", *base, "--size", "3"]), 0)
            write_jsonl(self.base / "scores.jsonl", [evaluation()])
            self.assertEqual(main(["leaderboard", *base, "--results", str(self.base / "scores.jsonl")]), 0)
        self.assertTrue((self.data / "reports/leaderboard.md").exists())

    def test_env_credentials_and_openai_compatible_client(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test-openai-env-key"}, clear=False):
            try:
                self.assertEqual(credential("openai"), "test-openai-env-key")
                self.assertIn("test-openai-env-key", SECRETS)
            finally:
                SECRETS.discard("test-openai-env-key")
        with patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-or-env-key"}, clear=False):
            try:
                self.assertEqual(credential("openrouter"), "test-or-env-key")
                self.assertIn("test-or-env-key", SECRETS)
            finally:
                SECRETS.discard("test-or-env-key")
        with patch.dict("os.environ", {"OPENAI_COMPAT_API_KEY": "test-compat-key", "OPENAI_BASE_URL": "https://api.example.com/v1/"}, clear=False):
            try:
                self.assertEqual(credential("openai-compatible"), "test-compat-key")
                self.assertEqual(resolve_base_url("openai-compatible"), "https://api.example.com/v1")
                client = Client("openai-compatible")
                self.assertEqual(client.base_url, "https://api.example.com/v1")
                response = {"choices": [{"message": {"content": "兼容接口细纲"}, "finish_reason": "stop"}]}
                with patch.object(client, "post", return_value=response) as post:
                    self.assertEqual(client.complete("deepseek-chat", "s", "u", effort="high"), "兼容接口细纲")
                    self.assertEqual(post.call_args.args[0], "/chat/completions")
                    self.assertEqual(post.call_args.args[1]["reasoning_effort"], "high")
            finally:
                SECRETS.discard("test-compat-key")
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(ValueError):
                resolve_base_url("openai-compatible")
        with self.assertRaises(ValueError):
            resolve_base_url("openai-compatible", "ftp://invalid.example.com")
        parsed = parser().parse_args([
            "run-track", "--track", "standard_summary", "--run-id", "ds_run",
            "--provider", "openai-compatible", "--base-url", "https://api.deepseek.com/v1", "--model", "deepseek-chat",
        ])
        self.assertEqual(parsed.provider, "openai-compatible")
        self.assertEqual(parsed.base_url, "https://api.deepseek.com/v1")
        parsed_eval = parser().parse_args([
            "eval", "--run-id", "ds_run", "--judge-backend", "openrouter",
            "--base-url", "https://openrouter.ai/api/v1", "--judge-model", "anthropic/claude-sonnet-4",
        ])
        self.assertEqual(parsed_eval.judge_backend, "openrouter")
        self.assertEqual(parsed_eval.base_url, "https://openrouter.ai/api/v1")

    def test_cli_module_subprocess(self):
        proc = subprocess.run([sys.executable, "-m", "benchmark.cli", "--help"], cwd=ROOT,
                              capture_output=True, encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("build-pool", proc.stdout)


if __name__ == "__main__":
    unittest.main()
