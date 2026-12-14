# FigureSmith：科研数据可视化 Skill

## 好任务

科研数据可视化最常见的失败不是“画不出来”，而是**图看起来漂亮，但结论已经被悄悄改掉**：图型与数据不匹配（无序分类画饼图、时间序列画并列柱）、坐标轴与单位缺失或错位、误差线不说明是 SD 还是 SEM、显著性检验与多重校正不写、色标范围与数据不一致、中文出方框、导出分辨率或尺寸不符合栏宽、清洗与统计口径没有留下记录、换台机器重跑得到另一张图。本题的三个固定案例以真实科研数据（题面说明为 UCI Concrete / Iris / Wine 的完整快照与 SQLite 数据库）运行 Skill，并比较“加载 Skill”与“基础 Agent”的结果——也就是说，作品必须是一条**在陌生数据上可重复运行的图件生产链**，而不是一张预先画好的图。

这件事值得做，因为研究者真正需要的是：给出结果，也保留计算依据——图上每个视觉元素都能对回源数据，图注能独立读懂，他人能按交付的代码与记录重跑。FigureSmith 把这套链条做成了无第三方强依赖、能在容器环境中降级的 Skill。

## 好作品

**输入**：`/input/case.json` + `/input/task.md` + 数据文件（CSV/TSV/TXT/JSON/XLSX/SQLite，支持宽表、长表、缺失值、中文字段、日期时间、多表 SQLite）。**输出**：`/app/output` 下的 `result.json`、`figures/`（SVG + 300 dpi PNG + PDF，单栏 3.5 in / 双栏 7.2 in）、`code/`（实际使用的引擎副本、完整规格、每图可复跑脚本）、`captions/`（中英双语图注）、`data/`（清洗快照与逐列体检）、`stats/`（描述统计、检验、相关矩阵、回归）、`qa/`（程序化 QA 报告）、`log.json`。

**使用方式**（与脚本 `--help` 一致）：

```bash
python /skills/weekly-skill/scripts/viz_inspect.py --input-dir /input --out /app/work/inspect.json
python /skills/weekly-skill/scripts/viz_pipeline.py --input-dir /input --spec /app/work/spec.json --output-dir /app/output
python /skills/weekly-skill/scripts/viz_qa.py --output-dir /app/output
```

时间紧时 `viz_pipeline.py --input-dir /input --output-dir /app/output --auto` 按任务文本 + 数据画像自动选图；`SKILL.md` 要求 Agent 先体检、再把任务逐条映射到规格、最后用 `viz_qa.py` 验证。

**关键流程**：读取 → 逐列体检（类型/缺失/异常/分组/相关）→ 选图（推荐 + 理由 + 备选 + 明确拒绝饼图等不合适的图型）→ 规格校验（未知列/非法字段给出可用列与报错）→ 数据准备（逐图 complete-case，不插补、不去重，排除行可追溯）→ 统计（Welch t / Mann-Whitney U / ANOVA / Kruskal-Wallis、Holm 校正、Pearson/Spearman、OLS + 95% CI）→ 绘制 → 图注自动生成 → 程序化 QA → 合同字段回填。所有图型覆盖：`box`、`violin`、`strip`、`bar`、`hist`、`scatter`、`line`、`corr`、`heatmap` 以及 `composite` 多面板；可指定误差类型（SD/SEM/95% CI）、显著性检验与校正、对数轴、连续/分类颜色、色标、面板编号、单位与标题。

**关键设计**：

1. **双后端同一份数据**：matplotlib 可用时输出矢量 + 300 dpi PNG/PDF；缺 matplotlib，或缺 CJK 字体但标签含中文时，自动切换到纯标准库 SVG 渲染器（覆盖全部图型），不会因环境变化崩溃；SVG-only 时如实标记 `missing_formats` 与 `status: partial`。
2. **元素与数据一致性校验**：程序核对绘制点数/分箱总数、箱线四分位、柱高、回归 r、相关矩阵范围、热图色标范围、轴范围覆盖、SVG 文本层轴标目、PNG 签名与 pHYs DPI、PDF 签名、图注 n/误差定义/检验方法、灰度冗余编码；结果写入每图 `checks` 与 `qa/qa_report.json`。
3. **可复核、可重跑**：输出实际使用的 `viz_engine.py`、`spec.json`、清洗快照和单图脚本 `code/<id>.py`；脚本内嵌规格并默认读取清洗快照，可独立重新渲染。
4. **诚实的异常处理**：规格错误、不可读数据、缺失列、小样本、类别过多、非正值对数轴、格式降级、单位缺失都会显式记录在 `result.json` 的 `uncertainty`/`limitations` 或图注里；不会编造缺失数据、单位或统计显著性。
5. **合同兼容**：`case.json`（或 `task.md` 的输出约定小节）里的 `output_contract` 字段会被逐项映射为 `result.json` 顶层键，映射方式记在 `contract_fields`/`contract_fill`；`viz_qa.py` 独立检查这些字段与所有引用文件。

**适用条件与边界**：适用于纯数据图（分布、比较、关系、趋势、相关、矩阵、多面板）；不做示意图/流程图/架构图、照片处理、交互式仪表盘、实验设计、因果推断、缺失值插补；SVG 兜底不产出 PNG/PDF、不转曲文字、violin 为分位数近似轮廓。详细限制见 `README.md`。

## 好效果

> 以下是本次开发中**实际运行过**的本地验证。没有在平台隐藏案例上运行过，也没有平台白板对照数据；这里的“效果”是本地可复现的证据，不是平台评分。

**1. 四个脚本自检全部通过（退出码 0）**

- `viz_engine.py --self-test`：统计函数（t 双侧 p、Pearson、OLS、Mann-Whitney 精确 p、ANOVA、Kruskal-Wallis、Holm）、CSV/JSON/SQLite 读取、自动规格、规格校验、SVG 与 matplotlib 渲染、逐项一致性检查。
- `viz_inspect.py --self-test`：体检、推荐图型、建议规格写入与回读。
- `viz_pipeline.py --self-test`：端到端生成 `result.json`、合同字段、图件/代码/图注/QA/统计，并实际调用生成的 `code/fig1.py` 复跑（退出码 0）；另外验证非法规格会回退并标 `partial`。
- `viz_qa.py --self-test`：审计通过；故意删除一个图件后审计能报 FAIL。

**2. 三份自造数据全流程（常规 / 边界 / 缺失+中文字段）**

| 数据 | 特点 | 运行方式 | 实际结果 |
|---|---|---|---|
| `regular/iris_like.csv` | 90 行、3 个物种 × 30、4 个连续变量、英文列名 | 手写规格（箱线+散点 2 面板）与 `--auto` 各跑一次 | 均 `status=complete`，QA 0 FAIL；散点回归 r 与原始点重算一致；图注报告 n=90 与单位 cm；`code/fig1.py` 复跑退出码 0 |
| `boundary/wide_measurements.csv` | 宽表、9 行、一组 n=3、1 条重复行、常数传感器列、负值 delta、5 个数值列 | 手写规格（4 面板 composite + 柱状图）与 `--auto` 各跑一次 | 均 `complete`、QA 0 FAIL；重复行保留并在图注/`cleaning` 中计数；常数/被任务排除的列未被自动作图；负值柱高与数值标签位置正确；`fig1.py`、`fig2.py` 复跑退出码 0 |
| `missing_cjk/clinical.csv` | 40 行、中文列名/中文标题/中文分组、血红蛋白缺失 4 行、年龄缺失 1 行、性别缺失 1 行、日期列、单位 g/L（来自数据字典） | 手写规格（箱线+散点）与 `--auto` 各跑一次；另强制 `--renderer svg` | matplotlib 两次均 `complete`、QA 0 FAIL，箱线 n=35、散点 n=34，排除行数与涉及列写入图注；中文标签使用已安装 CJK 字体无方框；强制 SVG 时状态为 `partial`、产出 2 个 SVG（无 PNG/PDF）并如实记录；`fig1.py`/`fig2.py` 复跑退出码 0 |

**3. 额外鲁棒性验证（均已实际执行）**

- **日期时间**：12 行 `date,group,value` 数据，自动选图生成折线；matplotlib 日期轴刻度修正后目视检查可读，SVG 日期刻度正确。
- **XLSX**：用 openpyxl 生成 6 行 `.xlsx`，标准库解析读取，自动箱线图 `complete`。
- **SQLite 多表 + 长变量名**：300 行、9 个数值变量（列名仿 Concrete，含 `concrete_compressive_strength`），SQLite 两张表；自动选中任务指定的 `concrete_data`，生成“散点回归 + 9×9 相关热图”两面板图；相关刻度自动换行/旋转，QA 0 FAIL；强制 SVG 也能生成并目视检查（刻度截断/换行策略生效）。
- **非法规格回退**：把散点 y 写成不存在的列 `petal_area`，流水线记录 `spec validation failed`、自动回退、`status=partial`、QA 仍可运行；`uncertainty` 中保留原始错误。
- **SQLite SQL/表指定**：用 `data: {"source":"concrete.sqlite","sql":"SELECT * FROM concrete_data WHERE age >= 28"}` 生成散点子集图，用 `{"source":"concrete.sqlite","table":"concrete_data"}` 生成按 age 分组的箱线图；状态 `complete`、QA 0 FAIL，两条复跑脚本都退出码 0。
- **多样化输出合同字段**：构造 12 个字段（`figure_file`、`caption_text`、`code_file`、`status`、`uncertainty_notes`、`chart_type`、`data_sources`、`figure_metadata`、`sample_size`、`notes`、`result_summary`、`figure_count`），全部写入 `result.json` 顶层，`contract_fill` 说明每个字段的映射来源（direct/语义映射），QA 通过。
- **复跑**：对最终验证矩阵中 16 个运行目录生成的 `code/<id>.py`（共 21 个脚本，含 4 面板 composite、中文图、SQL 子集图和日期折线）全部实际执行，退出码均为 0 并产出 SVG。
- **独立审计**：对最终验证矩阵的 16 个输出目录运行 `viz_qa.py` 逻辑（`audit_output`），全部 `ok=True`，包括 SVG-only 的 `missing_cjk/svg`、`datetime/svg`、`concrete/svg`、`png-only` 的 `missing_cjk/pngonly`、规格回退的 `regular/bad`、SQL/表指定的 `concrete/sql` 与多样化合同字段的 `contract/auto`；单次完整流水线在本机耗时约 0.8–2.1 秒（16 次运行总计约 22 秒）。

**4. 目视与自动检查**

- 用一个覆盖 10 种图型 + composite 的合成数据测试脚本，在 matplotlib 与 SVG 两个后端各渲染一遍，所有图型均无 FAIL 检查项；目视检查了 matplotlib 的 composite、box（含 hue）、bar（含 hue）、scatter、line、corr 以及中文箱线/散点、SQLite concrete-like 两面板、日期折线，并用本机 Edge 无头模式把 SVG 兜底的 composite、box、scatter、corr、heatmap、concrete-like、日期折线转成 PNG 目视复核。检查中发现的真实问题（面板拥挤、日期刻度重叠、长变量名刻度碰撞、负值柱标签位置、SVG 点过大等）已修复并重新运行验证。
- 灰度/色觉冗余：分类 hue 的箱线/柱状用填充纹理、散点用标记形状、折线/直方步线用线型，程序计算颜色亮度差并记录冗余方式；相关/热图用固定范围色标与数值标注。
- 没有做过的检查（因此不写）：没有在真实 Windows/Linux 容器镜像中卸载 matplotlib 验证自动降级（SVG 路径通过 `--renderer svg` 强制验证）；没有对正式 UCI Concrete/Iris/Wine 数据运行；没有平台白板对照；没有测超大表格（>10 万行）或复杂多表 JOIN；没有验证 Microsoft Word/Adobe Illustrator 打开 PDF/SVG 的兼容性。

**诚实结论**：在本地合成数据与上述边界场景中，Skill 能稳定产出与数据一致的图件、可复跑代码、双语图注、统计与 QA 记录，并在缺失/非法输入与缺失依赖时有明确的降级与记录；正式平台三案例的表现需由平台运行结果判定。
