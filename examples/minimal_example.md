# 最小调用示例（示例）

> 本文件是接口示例，不是正式案例结果。下面所有输入数据都是本地自造的小样本；输出摘录来自本地实际运行（2026-12-14，Python 3.11，matplotlib 3.11.2），仅用于说明接口与输出结构。

## 1. 输入目录

示例把三个文件放进 `/input`（本地可换任意目录）：

`task.md`

```markdown
# Task

Compare score between the control and treated groups with a boxplot, show every observation, and annotate statistical significance.
```

`case.json`

```json
{
  "case_id": "example-minimal",
  "task": "Compare score between control and treated groups with a boxplot; show all points.",
  "output_contract": {
    "figure_paths": {"type": "array"},
    "caption": {"type": "string"},
    "code_paths": {"type": "array"},
    "status": {"type": "string"},
    "uncertainty": {"type": "array"}
  }
}
```

`scores.csv`

```csv
group,score
control,5.1
control,5.8
control,6.0
control,5.5
control,6.2
treated,6.4
treated,7.1
treated,6.9
treated,7.3
treated,6.8
```

## 2. 图件规格 `spec.json`

```json
{
  "language": "en",
  "width": "single",
  "figures": [
    {
      "id": "fig1",
      "chart": "box",
      "x": "group",
      "y": "score",
      "show_points": true,
      "significance": "pairwise",
      "title": "Score by group"
    }
  ]
}
```

也可以不写规格，直接让流水线按任务与数据自动选图（示例中同样会选箱线图）：

```bash
python /skills/weekly-skill/scripts/viz_pipeline.py --input-dir /input --output-dir /app/output --auto
```

## 3. 运行

```bash
python /skills/weekly-skill/scripts/viz_inspect.py --input-dir /input --out /app/work/inspect.json
python /skills/weekly-skill/scripts/viz_pipeline.py --input-dir /input --spec /app/work/spec.json --output-dir /app/output
python /skills/weekly-skill/scripts/viz_qa.py --output-dir /app/output
```

本次示例运行的输出（示例）：

```
[inputs] case_id=example-minimal task_chars=... datasets=['scores.csv'] load_errors=0
[profile] 1 table(s) profiled; warnings=1
[spec] source=file figures=['fig1:box']
[render] fig1 (box) via matplotlib: svg, png, pdf
[captions] 1 caption file(s)
[code] 1 replay script(s) + engine + spec
[qa] fail=0 warn=0
[done] status=complete figures=1 figures_failed=0
Status: complete; figures: 1; QA fail/warn: 0/0
```

## 4. 输出目录

```
/app/output/
  result.json
  figures/fig1.svg
  figures/fig1.png
  figures/fig1.pdf
  code/fig1.py
  code/viz_engine.py
  code/spec.json
  captions/fig1.md
  captions.md
  data/clean/ds1_scores.csv
  data/profile.json
  data/summary.json
  stats/summary.json
  qa/qa_report.json
  qa/qa_report.md
  log.json
```

## 5. `result.json` 摘录（示例）

```json
{
  "case_id": "example-minimal",
  "status": "complete",
  "figure_paths": ["figures/fig1.svg", "figures/fig1.png", "figures/fig1.pdf"],
  "code_paths": ["code/fig1.py"],
  "caption": "Figure 1. Distribution of score by group. ... n = 10 observations were used from 10 source rows. Data source: scores.csv.",
  "contract_fields": ["figure_paths", "caption", "code_paths", "status", "uncertainty"],
  "contract_fill": {
    "figure_paths": "direct",
    "caption": "direct",
    "code_paths": "direct",
    "status": "direct",
    "uncertainty": "direct"
  }
}
```

图注全文（示例）：

> Figure 1. Distribution of score by group. Boxes show the median and interquartile range (IQR); whiskers extend to the most extreme observations within 1.5 × IQR; individual observations are overlaid with horizontal jitter. Group sizes: control: n = 5; treated: n = 5. Pairwise group comparisons used two-sided Welch's t-test or Mann-Whitney U test (selected per pair) with Holm correction for multiple comparisons. The omnibus test (Kruskal-Wallis test) gave p = 0.00902. Significance: * p < 0.05, ** p < 0.01, *** p < 0.001; only comparisons with adjusted p < 0.05 are annotated (1 pair(s)). n = 10 observations were used from 10 source rows. Data source: scores.csv.

本次示例中两组比较的 Mann-Whitney U 精确检验 `p = 0.00793651`，Holm 校正后仍为 `0.00793651`，因此图上标注了 `**`。这些数值来自 `stats/summary.json` 的 `significance.pairs`。

## 6. 复跑

```bash
python /app/output/code/fig1.py --data /app/output/data/clean/ds1_scores.csv --out-dir /app/work/replay --formats svg
```

`--data` 默认就是随输出附带的清洗快照，可省略；`--out-dir` 默认写到输出目录旁的 `figures/`。复跑脚本导入同目录下的 `viz_engine.py`，用内嵌规格重新渲染并打印一份 JSON 摘要。
