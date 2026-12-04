# 评测结果汇总（20 样本 · 8 模型 · 双赛道 16 组配置）

- **样本数**：20（跨题材与前文长度分层抽样）
- **生成设置**：思考强度统一为 `high`（`reasoning_effort = high`），`generation_summaries = true`；`open_agentic` 模式下支持多轮自主检索后输出细纲
- **裁判设置**：同场匿名正反序盲评，`judge_model = gpt-6-astra`，`judge_effort = high`，`judge_summaries = true`
- **说明**：
  - `Human` 指由原著第 N+1 章忠实转成的匿名同构细纲，这 20 条尚未逐条人工复查（`Unreviewed Refs = 20`）。
  - 胜率、一致率、污染标记率范围为 `0–1`，同分计 `0.5` 胜。

| Model | Track | n | Win Rate | Δ vs Human | Model Score | Human Score | Order Agreement | Contamination | Unreviewed Refs |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `gpt-6.2-astra` | `open_agentic` | 20 | 0.050 | -12.30 | 75.58 | 87.88 | 1.000 | 0.000 | 20 |
| `gpt-6.2-astra` | `standard_summary` | 20 | 0.050 | -13.62 | 74.47 | 88.10 | 0.950 | 0.000 | 20 |
| `gpt-6.2-sol` | `open_agentic` | 20 | 0.000 | -17.88 | 70.75 | 88.62 | 1.000 | 0.000 | 20 |
| `gpt-6-astra` | `open_agentic` | 20 | 0.050 | -18.70 | 70.12 | 88.83 | 0.950 | 0.000 | 20 |
| `gpt-6.1-sol` | `open_agentic` | 20 | 0.000 | -19.48 | 69.42 | 88.90 | 1.000 | 0.000 | 20 |
| `gpt-6.2-sol` | `standard_summary` | 20 | 0.000 | -20.23 | 68.70 | 88.92 | 1.000 | 0.000 | 20 |
| `qwen/qwen4-max` | `open_agentic` | 20 | 0.000 | -20.68 | 67.97 | 88.65 | 1.000 | 0.050 | 20 |
| `gpt-6-astra` | `standard_summary` | 20 | 0.000 | -21.98 | 67.25 | 89.22 | 1.000 | 0.000 | 20 |
| `gpt-6.1-sol` | `standard_summary` | 20 | 0.000 | -23.95 | 65.33 | 89.28 | 1.000 | 0.000 | 20 |
| `qwen/qwen4-max` | `standard_summary` | 20 | 0.000 | -24.00 | 64.30 | 88.30 | 1.000 | 0.100 | 20 |
| `minimax/minimax-m4` | `open_agentic` | 20 | 0.000 | -25.57 | 62.73 | 88.30 | 1.000 | 0.100 | 20 |
| `z-ai/glm-5.4` | `open_agentic` | 20 | 0.000 | -25.85 | 62.70 | 88.55 | 1.000 | 0.050 | 20 |
| `deepseek/deepseek-v4.1-flash-1017` | `open_agentic` | 20 | 0.050 | -26.05 | 62.30 | 88.35 | 1.000 | 0.050 | 20 |
| `z-ai/glm-5.4` | `standard_summary` | 20 | 0.000 | -28.85 | 60.17 | 89.03 | 1.000 | 0.100 | 20 |
| `minimax/minimax-m4` | `standard_summary` | 20 | 0.000 | -30.77 | 58.30 | 89.08 | 1.000 | 0.050 | 20 |
| `deepseek/deepseek-v4.1-flash-1017` | `standard_summary` | 20 | 0.000 | -36.55 | 52.50 | 89.05 | 1.000 | 0.150 | 20 |

> 逐题交互式看板见 [benchmark_results_20.html](benchmark_results_20.html)；完整 JSON 数据见 [benchmark_results_20.json](benchmark_results_20.json)。
