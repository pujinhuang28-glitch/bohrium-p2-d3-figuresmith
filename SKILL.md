---
name: figure-smith
description: "科研数据可视化 Skill：把 CSV/TSV/JSON/XLSX/SQLite 科研数据做成可投稿图件、可复跑绘图代码与双语图注。触发条件：输入目录包含 case.json 与 task.md；任务要求绘制或评判论文配图/科研图表；需要图表选择、坐标轴与单位、误差线（SD/SEM/95%CI）、显著性标注、色标、多面板编号、单栏/双栏尺寸、SVG/PDF/300dpi PNG 导出、中文标签、灰度/色觉障碍可读性、图表元素与源数据一致性校验、按 output_contract 输出 result.json；或用户问“这批数据用什么图好/怎么画成论文图”。"
---

# FigureSmith — 科研数据可视化（结果 + 计算依据）

把“一份科研数据 + 任务描述”变成：**可直接使用的图件**（SVG/PDF/300 dpi PNG）、**可复跑的绘图代码**、**中英双语图注**、**统计与数据体检记录**、**QA 报告**和 **`result.json`**。所有视觉元素来自同一份准备好的数据，程序会逐项核对。

## 何时使用

- 运行环境给出 `/input/case.json` + `/input/task.md` + 数据文件（CSV/TSV/TXT/JSON/XLSX/SQLite），要求按 `output_contract` 产出图件与 `result.json`；这是本 Skill 的主场景。
- 用户有一份科研数据，要求“画论文图 / 图件要能投稿 / 用什么图 / 加误差线或显著性 / 导出矢量图 / 中文不会乱码 / 多面板 / 灰度可读”。
- 不适用：示意图、流程图、架构图、照片处理、图像后期美化；不做实验设计、因果推断、缺失值填补或统计方法创新。

## 快速开始（3 步，命令与脚本 `--help` 一致）

工作目录约定：`/input` 是输入，`/app/work` 放中间产物，`/app/output` 放最终交付。脚本位于 `/skills/weekly-skill/scripts/`（本机路径可用 `--input-dir` 等参数替换）。

1. **体检 + 选图建议**（只读输入，不写 `/app/output`）：

```bash
python /skills/weekly-skill/scripts/viz_inspect.py --input-dir /input --out /app/work/inspect.json
```

2. **按任务写图件规格 `/app/work/spec.json`，然后出图**（二选一）：

```bash
python /skills/weekly-skill/scripts/viz_pipeline.py --input-dir /input --spec /app/work/spec.json --output-dir /app/output
```

```bash
python /skills/weekly-skill/scripts/viz_pipeline.py --input-dir /input --output-dir /app/output --auto
```

3. **独立审计输出**（退出码 0 才表示没有 FAIL）：

```bash
python /skills/weekly-skill/scripts/viz_qa.py --output-dir /app/output
```

脚本自带自检（不需要任何输入文件）：

```bash
python /skills/weekly-skill/scripts/viz_engine.py --self-test
python /skills/weekly-skill/scripts/viz_inspect.py --self-test
python /skills/weekly-skill/scripts/viz_pipeline.py --self-test
python /skills/weekly-skill/scripts/viz_qa.py --self-test
```

## 标准执行流程（严格按顺序）

1. **读输入**：读取 `case.json`、`task.md`、数据字典/README；确认 `case_id` 与 `output_contract` 字段。只依据实际文件，不凭文件名猜内容；PDF 等无法解析的二进制材料不要当成数据，必要时在不确定性中说明。
2. **先体检**：运行 `viz_inspect.py`。它会列出每个表/工作表的列类型、缺失率、异常值、分组结构与相关性，并给出推荐图型（推荐 + 理由 + 备选 + 明确不建议的图型）和一个可直接运行的自动规格。若输入里有多个表或 SQLite 多张表，以任务/数据字典指定者为准。
3. **选图与编码**：根据“数据类型 × 分析目的”决定图型（见下方速查表）。同一批数据不同论点要选不同图；维度太多就拆面板（`composite`）而不是硬塞。不要用饼图表示占比（会替换为排序柱状并在图注中记录理由），不要用双 Y 轴、3D 柱/饼、rainbow/jet 色图；x 为无序分类时不要连折线；小样本不要只画均值柱。
4. **写规格**：把任务要求逐条映射到 `/app/work/spec.json`：数据源、图表类型、x/y/分组/颜色、单位、误差线类型、显著性检验、对数轴、面板标题、图注覆盖。字段说明见 `examples/spec_reference.md`；字段默认值与约束以 `viz_engine.py` 的校验为准。**任务里点名的每一列、每个期望的图表元素都要在规格里出现**；任务没提但数据字典给出了单位，要写入 `units`。
5. **执行流水线**：`viz_pipeline.py` 依次：读取 → 体检 → 校验/构建规格 → 准备数据（complete-case、不插补、不去重，逐图报告排除行）→ 统计（描述统计、Welch t / Mann-Whitney U / ANOVA / Kruskal-Wallis、Holm 校正、Pearson/Spearman、OLS + 95% CI）→ 绘制 → 自动双语图注（n、误差定义、检验与校正、数据来源）→ 程序化 QA → 写出图件、代码、图注、统计、`result.json`。任一步失败会保留已完成的产物，并把状态标为 `partial` 或 `failed`。
6. **看 QA 再决定是否重跑**：打开 `/app/output/qa/qa_report.json` 与 `result.json`。若 `fail > 0` 或状态为 `partial`，优先修正规格（列名、分组层级、单位、检验方法、列宽）后重跑；不要手工改图或伪造通过。若 `viz_pipeline.py` 因规格错误自动回退到自动选图，`result.json` 的 `uncertainty` 与 `chart_selection` 会说明；此时应检查回退图是否满足任务，必要时写新规格重跑。
7. **自动模式兜底**：时间紧或任务很常规时，可用 `--auto`。它按任务关键词与数据画像选图（多变量相关 → 相关热图；两连续变量 → 散点+回归；分类+连续 → 箱线+点；时间/剂量 → 折线+误差带；多目标比较 → 多面板）。自动结果仍要过 QA；自动选图不能替代对任务原文的核对。
8. **结束前核验**：`viz_qa.py` 退出码为 0；`result.json` 含 `case_id` 且包含 `output_contract` 的全部字段（流水线会把字段以顶层键写入，并在 `contract_fields`/`contract_fill` 中说明映射来源）；`status` 与实际情况一致；图注中的 n 与统计文件一致；`figures/`、`code/`、`captions/`、`data/`、`stats/`、`qa/` 均存在。

## 图型速查（selection guardrails）

| 数据形态 | 推荐 | 备选 | 不应使用 |
|---|---|---|---|
| 1 个连续变量看分布 | 直方图（显式分箱与 n） | 箱线 / 条带图（n 小） | 饼图、折线 |
| 1 分类 + 1 连续，组间比较 | 箱线 + 个体点（n<10 必叠点） | 小提琴 + 点；n≥30 可用均值柱 + 误差 | 裸均值柱、饼图 |
| 2 连续变量看关系 | 散点 + OLS + 95% CI 带 | 分面/分组着色、相关热图 | 无序 x 连折线、双 Y 轴 |
| 时间/剂量 vs 连续 | 折线与均值 + 误差带（定义误差与 n） | 分面折线 | 并列柱、双 Y 轴 |
| 多连续变量看相关 | 相关热图（固定 [-1,1] 发散色标） | 散点矩阵（2–8 变量） | rainbow/jet、3D 表面 |
| 分类 × 分类矩阵看数值 | 热图（单一聚合 + 色标） | 分面柱状 | 3D 柱 |
| 构成/占比 | 排序柱状/堆叠柱 | 100% 堆叠柱 | 饼图/3D 饼 |
| 多维分组 | 颜色 + 标记/线型/填充纹理冗余编码 | 拆面板（`composite`） | 超过 8 类硬塞颜色 |

编码与标注硬规则：

- **位置编码优先**；颜色只做第二通道。分类颜色用 Okabe-Ito 色盲友好调色板，并同时用填充纹理（箱线/柱）、标记形状（散点）或线型（折线/直方步线）做冗余编码；灰度检查由程序执行并写入 QA。
- **单位**：数据字典或任务给出的单位写入 `units` 或 `xlabel`/`ylabel`；没有单位时不要编造，轴标目保留原始列名，并在 `uncertainty` 中记录缺单位。
- **误差线/带**：必须有图注定义（SD / SEM / 95% CI）与每点/每柱 n；`bar`/`line` 在 n≥2 时计算，`agg=sum/count` 不画误差。
- **显著性**：只有任务要求或明显需要时才开启（`significance: pairwise`）；默认检验为“每组 n≥30 且 |偏度|≤1 用 Welch t，否则 Mann-Whitney U（双侧）”，整体检验用 ANOVA/Kruskal-Wallis，多重比较用 Holm 校正，图注写明。图件规格可指定 `test`：`auto`/`welch_t`/`mann_whitney`/`anova`/`kruskal_wallis`。
- **色标**：相关热图固定 `[-1, 1]` 发散色标；数值热图色标范围等于数据最小/最大值；连续颜色散点带色标。不要用 rainbow/jet。
- **面板**：多面板用 `chart: "composite"` + `layout`，面板 id 自动为 a/b/c…，标题包含面板编号。
- **导出**：默认 `svg,png,pdf`；单栏 3.5 in、双栏 7.2 in；PNG 300 dpi（`--dpi` 可改）；PDF 用 TrueType 嵌入字体；SVG 保留可编辑文本。

## 规格 JSON（最小说明；完整字段见 `examples/spec_reference.md`）

顶层：

```json
{
  "language": "en",
  "width": "single",
  "dpi": 300,
  "formats": ["svg", "png", "pdf"],
  "units": {"value": "MPa"},
  "figures": [
    {
      "id": "fig1",
      "chart": "box",
      "x": "group",
      "y": "value",
      "show_points": true,
      "significance": "pairwise",
      "error": "sd",
      "bins": "auto",
      "regression": true,
      "log_x": false,
      "log_y": false,
      "title": "",
      "xlabel": "",
      "ylabel": "",
      "caption": ""
    }
  ]
}
```

- `chart` 取值：`box` `violin` `strip` `bar` `hist` `scatter` `line` `corr` `heatmap` `composite`。`pie` 会被拒绝并替换为排序柱状（记入图注与 `chart_selection.rejected`）。
- 各图型必需字段：`box/violin/strip`: `y`，可选 `x`/`hue`；`bar`: `x` +（`y` 或 `agg:"count"`），可选 `hue`/`agg`/`error`；`hist`: `x`，可选 `hue`/`bins`/`density`；`scatter`: `x`,`y`，可选 `hue`/`regression`；`line`: `x`（数值或日期）,`y`，可选 `hue`/`error`；`corr`: 可选 `columns` 与 `method`（`pearson`/`spearman`）；`heatmap`: `x`,`y`,`z`，可选 `agg`；`composite`: `panels` 列表与可选 `layout: [rows, cols]`。
- 数据来源默认取唯一/自动选中的表；多表时写 `"data": {"source": "file.sqlite", "table": "concrete_data"}` 或 `{"source": "data.csv"}`，SQLite 也支持 `{"sql": "SELECT ..."}`（单条 SELECT/WITH）。
- 逐图默认/自动行为：`show_points: "auto"`（箱线 n≤400 或最小分组 n<10 时叠点；柱状最大组 n≤30 时叠点）；`error` 默认 `bar: sd`、`line: sem`；`significance` 默认 `none`；`annotate_values` 默认柱状 ≤16 个柱时开启、热图单元格 ≤144 时开启；`hue` 类别 >8 会报错（请拆图或改用连续颜色）；`corr` 超过 12 个变量默认不写单元格数字（数值在 `stats/summary.json`）。
- `box/violin/strip/bar` 的 `x` 若为数值列且水平数 ≤30，会按数值排序当作分组；水平数 >30 会报错。`hist` 的 `x`、`scatter` 的 `x/y`、`y` 等必须是数值列（允许少量字符串数字，但会按数值解析；非数值会报错）。`line` 的 `x` 支持数值和日期（`YYYY-MM-DD` 等），不支持无序分类。
- 规格写错（未知列、未知图型、缺必填字段、非数值 y 等）时：流水线记录 `spec validation failed`，自动回退到 `--auto` 的选图，状态为 `partial`，并在 `uncertainty`/`chart_selection` 写明。若任务要求的就是那些列，请按报错修正后重跑，而不要接受回退图。

## 输出目录（`/app/output`）

```
result.json                 # case_id、状态、图/代码/图注路径、统计、QA、不确定性、合同字段
figures/<id>.svg/.png/.pdf  # 图件（矢量优先 + 300dpi PNG）
code/<id>.py                # 该图的可复跑脚本（内嵌规格，默认读 data/clean 快照）
code/viz_engine.py          # 实际使用的引擎副本
code/spec.json              # 完整规格
captions/<id>.md            # 每图双语图注
captions.md                 # 全部图注
data/clean/*.csv            # 清洗快照（完整行，缺失留空，未插补）
data/profile.json           # 每列体检、缺失、异常、分组、相关
data/summary.json           # 数据字典摘要
stats/summary.json          # 每图统计、检验、相关矩阵、回归系数
qa/qa_report.json/.md       # 程序化 QA 明细
log.json                    # 步骤、环境探测、警告、耗时
```

`result.json` 的状态：

- `complete`：请求的图都生成、格式齐全、QA 无 FAIL、规格未回退；
- `partial`：至少一张图生成，但存在回退/缺格式/QA FAIL/输入加载错误——**必须看 `uncertainty`**；
- `failed`：一张图都没生成（仍会写 `result.json`，`summary` 说明原因）。

退出码：`viz_pipeline.py` 0 = complete，2 = partial，1 = failed。`viz_qa.py` 0 = 无 FAIL，1 = 有 FAIL。

## 环境与降级（先探测再降级）

- 启动时探测 Python、`matplotlib`/`numpy`/`pandas`/`scipy`/`PIL`/`openpyxl`、中文字体（matplotlib 字体索引与 `fc-list :lang=zh`）、`pdftoppm`/`libreoffice`；结果写入 `provenance.environment` 与 `log.json`。
- **matplotlib 可用**：SVG + PNG + PDF；中文标签自动选已安装 CJK 字体（优先 Noto Sans CJK/Source Han/Microsoft YaHei/SimHei 等），并关闭 unicode minus 以防方框。若缺少 CJK 字体且标签含中文，自动改用纯 SVG 渲染器，避免豆腐块。
- **matplotlib 不可用**：纯标准库 SVG 渲染器（`--renderer svg` 可强制），图型覆盖 box/violin(近似)/strip/bar/hist/scatter/line/corr/heatmap/composite；只产出 SVG，PNG/PDF 记入 `missing_formats`，状态为 `partial`。**不会崩溃**；不会伪称产出了 PNG/PDF。
- **XLSX**：标准库 zipfile+XML 解析，无需 openpyxl；**.xls** 旧二进制不支持，会明确报错并在 `uncertainty` 记录。**SQLite** 用标准库 sqlite3；多表按任务/表名选取。
- 图表元素核对（程序化，写入每图 `checks`）：实际绘制点数/分箱总数与 used rows 一致；箱线 median/Q1/Q3 与原始值重算一致；柱高与均值/中位数/合计/计数重算一致；回归 r 与原始点重算一致；相关矩阵在 [-1,1] 且对角线为 1；热图色标范围等于单元格极值；轴范围覆盖数据；SVG 文本层含轴标目/面板标签；PNG 签名与 pHYs DPI；PDF 签名与 EOF；图注含 n；误差线有定义；显著性方法在图中注中；灰度可分性（颜色亮度差 + 冗余编码）。
- **缺数据/列不存在/全空列/无数值列**：不编造；写清 `failed`/`partial` 与原因，保留已生成的图与记录。

## 硬性纪律

1. 不提交预制答案：图、代码、图注、统计都必须在运行时由输入数据生成；示例文件里的输出只用于说明接口，并标明“示例/本地自造数据”，不得当作正式结果。
2. 不写令牌/密钥；不联网；不写死本机路径（默认 `/input`、`/app/output` 是运行约定，可通过参数覆盖）。
3. 不编造缺失数据、单位、统计显著性或软件状态；缺失、排除行、未提供的单位、降级渲染器、未产出的格式都要在 `result.json` 的 `uncertainty`、`limitations` 或图注里可见。
4. 不静默修改数据：不去重、不插补；每个图用其所需变量的 complete cases，逐图报告 `n_used` 与排除原因；重复行保留并计数。
5. 不向用户提问；在证据不足时采用最保守、可复核的做法，并把决定写进 `uncertainty` 或 `limitations`。
6. 结束时确保 `viz_qa.py` 通过；只有 `qa_report` 无 FAIL 且 `status=complete` 才能声称“完成”。

## 文件与版本

- `scripts/viz_engine.py`：核心库（数据加载/统计/选图/规格校验/双后端渲染/图注/一致性检查/自检）；`python viz_engine.py --version`。
- `scripts/viz_inspect.py`：输入体检、推荐与建议规格。
- `scripts/viz_pipeline.py`：端到端流水线与 `result.json` 组装。
- `scripts/viz_qa.py`：输出目录独立审计。
- `examples/spec_reference.md`：规格字段与图型完整参考；`examples/minimal_example.md`：最小调用示例（示例标注）。
- 版本：`1.0.0`。只依赖 Python 3 标准库；`matplotlib` 等均为可选项。
