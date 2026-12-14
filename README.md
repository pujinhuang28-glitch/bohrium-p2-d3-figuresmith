# FigureSmith — 科研数据可视化 Skill

版本：1.0.0

FigureSmith 把一份科研数据（CSV/TSV/TXT/JSON/XLSX/SQLite）和一份任务描述变成可投稿的图件、可复跑的绘图代码、双语图注、统计与数据体检记录、QA 报告和 `result.json`。它面向“输入目录含 `case.json` + `task.md` + 数据文件”的固定案例运行方式，也可在本地对任意数据目录使用。

## 包含内容

```
SKILL.md                      # Agent 入口：触发条件、流程、命令、规格与纪律
SUBMISSION.md                 # 提交说明：好任务 / 好作品 / 好效果
examples/spec_reference.md    # 规格 JSON 字段与图型完整参考
examples/minimal_example.md   # 最小调用示例（示例输出，不是正式案例结果）
scripts/
  viz_engine.py               # 核心库：加载/统计/选图/规格校验/双后端渲染/图注/QA
  viz_inspect.py              # 第 1-3 步：体检、推荐图型、建议规格
  viz_pipeline.py             # 端到端流水线与 result.json
  viz_qa.py                   # 输出目录独立审计
```

## 依赖与安装

- 必需：Python 3.8+（开发与验证环境为 Python 3.11）。**只用标准库**：`csv`、`json`、`sqlite3`、`zipfile`、`xml.etree`、`statistics`、`math`、`pathlib` 等；没有任何强制第三方依赖。
- 可选（运行时自动探测，缺失会降级）：
  - `matplotlib`（矢量 + 300 dpi PNG/PDF；缺失时使用纯标准库 SVG 渲染器）
  - `numpy`/`pandas`/`scipy`/`PIL`/`openpyxl`（即使存在也不被核心逻辑强制依赖；XLSX 由标准库解析）
  - 系统 CJK 字体（matplotlib 中文标签；缺失时自动改用 SVG 渲染器，文本依赖查看器字体）
- 安装：把本目录放到运行约定的 `/skills/weekly-skill/`（或任意目录，用脚本路径调用）。不需要网络、环境变量或外部 API。
- 默认路径：输入 `/input`、输出 `/app/output`；通过 `--input-dir`、`--output-dir` 等参数可覆盖。

## 快速开始

```bash
python /skills/weekly-skill/scripts/viz_inspect.py --input-dir /input --out /app/work/inspect.json
python /skills/weekly-skill/scripts/viz_pipeline.py --input-dir /input --spec /app/work/spec.json --output-dir /app/output
python /skills/weekly-skill/scripts/viz_qa.py --output-dir /app/output
```

不写规格时可直接自动选图（建议先看 `inspect.json` 的推荐）：

```bash
python /skills/weekly-skill/scripts/viz_pipeline.py --input-dir /input --output-dir /app/output --auto
```

## 命令行接口

所有脚本都支持 `--help` 与 `--version`，且都带 `--self-test`（不需要输入文件，成功退出码 0）。

| 脚本 | 主要参数 | 说明 |
|---|---|---|
| `viz_engine.py` | `--self-test`、`--version` | 核心库自检（统计、CSV/JSON/SQLite 读取、自动选图、规格校验、SVG 与 matplotlib 渲染、一致性检查） |
| `viz_inspect.py` | `--input-dir`（默认 `/input`）、`--case-file`、`--task-file`、`--out`、`--json`、`--self-test`、`--version` | 只读体检，打印环境、表结构、分组、相关、推荐图型；`--out` 写入完整 JSON（含建议规格） |
| `viz_pipeline.py` | `--input-dir`（默认 `/input`）、`--output-dir`（默认 `/app/output`）、`--spec` 或 `--auto`（互斥）、`--task-file`、`--case-file`、`--case-id`、`--renderer {auto,matplotlib,svg}`、`--formats`、`--width {single,double}`、`--dpi`、`--self-test`、`--version` | 端到端出图；退出码 0=complete、2=partial、1=failed |
| `viz_qa.py` | `--output-dir`（默认 `/app/output`）、`--json`、`--self-test`、`--version` | 独立审计：`result.json`、合同字段、图件签名/尺寸、图注、代码、统计与 QA 一致性；有 FAIL 时退出码 1 |

## 输出目录

```
/app/output/
  result.json
  figures/<id>.svg|.png|.pdf
  code/<id>.py               # 单图复跑脚本（内嵌规格，默认读 data/clean 快照）
  code/viz_engine.py         # 本次实际使用的引擎副本
  code/spec.json             # 完整规格
  captions/<id>.md           # 每图英文 + 中文图注
  captions.md
  data/clean/*.csv           # 清洗快照（完整行；缺失留空；未插补）
  data/profile.json          # 列类型、缺失、异常、分组、相关
  data/summary.json
  stats/summary.json         # 每图统计/检验/回归/相关矩阵
  qa/qa_report.json|.md
  log.json
```

`result.json` 顶层固定包含 `case_id`、`status`、`summary`、`figure_paths`、`code_paths`、`captions`、`statistics`、`quality_checks`、`uncertainty`、`limitations`、`method`、`provenance`、`data_summary`、`cleaning`、`chart_selection` 等；若 `case.json`（或 `task.md` 的输出约定小节）声明了 `output_contract`，每个字段都会被映射为顶层键，并记录在 `contract_fields` 与 `contract_fill`（`direct` / 语义映射 / `fallback`）。映射规则在 `scripts/viz_pipeline.py` 的 `fill_output_contract` 中可查。

## 关键设计

1. **先体检、再选图、后绘制**：`profile_data` 风格的列类型/缺失/异常/分组/相关体检 + 规则化选图建议；自动规格与手写规格都走同一套校验与准备代码。
2. **同一份准备数据双后端渲染**：matplotlib 与纯 SVG 共用 prepared data、轴范围、统计与图注，避免“两套图像不一致”；SVG 兜底覆盖 10 种图型，缺库时不崩。
3. **元素与源数据一致性校验**：不是只看文件存在。核对 plotted counts、箱线四分位、柱高、回归 r、相关矩阵范围、热图色标、轴范围、轴标目文本层、PNG DPI/签名、PDF EOF、图注 n/误差定义/检验方法、灰度可分性。结果写在每图 `checks` 与 `qa/qa_report.json`。
4. **可复跑**：输出里既有实际使用的引擎副本和规格，也有单图脚本（`code/<id>.py`），默认读取清洗快照，能独立重新渲染；`--data` 可指定原始数据文件。
5. **图注自动生成（中英）**：包含样本量、排除行/缺失说明、误差类型（SD/SEM/95% CI）、样本 n、显著性检验与多重比较校正、数据来源、面板 (a)(b) 说明；误差与显著性只在真正绘制时写入（不虚标）。单位缺失时如实记录到 `uncertainty`。
6. **诚实状态**：`complete` / `partial` / `failed`；规格回退、格式缺失、渲染降级、输入加载错误都会使状态变为 `partial` 并写入 `uncertainty`。不会把 SVG-only 降级说成完整产出。

## 退化矩阵

| 环境/输入情况 | 行为 |
|---|---|
| matplotlib + CJK 字体齐全 | SVG + PNG(300 dpi) + PDF；中文标签用可用 CJK 字体，`axes.unicode_minus=False` |
| matplotlib 可用但无 CJK 字体，标签含中文 | 自动改用纯 SVG 渲染器（文本可编辑、依赖查看器字体），缺 PNG/PDF → `partial` |
| matplotlib 缺失 | 纯 SVG 渲染器；只产出 SVG；`missing_formats` 记录 PNG/PDF → `partial` |
| 强制 `--renderer svg` | 同上，可用于验证兜底路径 |
| 规格引用不存在的列/非法字段 | 记录 `spec validation failed`，回退自动规格，`partial`；`viz_inspect` 的建议规格可辅助 |
| 宽表 | 自动/手写规格可把多个数值列画成 `composite` 分面（箱线/直方图）；`.xls` 旧格式明确不支持 |
| 缺失值 | complete-case（逐图列出排除行）；缺失率 ≥20% 在 profile 警告；不插补 |
| 重复行 | 保留并计数，写入图注与 cleaning 记录；不静默去重 |
| 小样本/单组 n<3 | 箱线改为以个体点为主，图注说明四分位不可靠 |
| 类别过多 | hue 类别 >8 报错并提示拆图/粗分组；x 分类 >30（箱线）或 >40（柱状/热图）报错 |
| 极长变量名 | 相关/热图刻度自动换行/截断显示，完整名称保留在统计 JSON |
| 日期时间 | 识别 `YYYY-MM-DD` 等格式；`line` 支持日期轴并自动格式化刻度 |
| SQLite | 自动列目录；任务/规格指定表名；也支持单条 SELECT 查询；`.xlsx` 用标准库解析 |
| 无法读取的数据文件 | 记录到 `load_errors` 与 `uncertainty`，其他可读表继续；全无表时 `failed` 并写 `result.json` |

## 自检

```bash
python scripts/viz_engine.py --self-test
python scripts/viz_inspect.py --self-test
python scripts/viz_pipeline.py --self-test
python scripts/viz_qa.py --self-test
```

每个自检独立创建临时目录与合成数据，不访问网络、不依赖本机路径。`viz_pipeline.py --self-test` 还会调用 `code/fig1.py` 复跑脚本以证明代码可执行；`viz_qa.py --self-test` 会故意删除一个图件并确认审计能报 FAIL。

## 适用范围与限制

- 适用：科研数据的纯数据图（分布、比较、关系、趋势、相关、矩阵、多面板组合），需要期刊/报告级尺寸、字体、导出与可复现证据的场景。
- 不适用：示意图/流程图/架构图、显微或照片图像处理、交互式仪表盘、实验设计、因果推断、统计方法创新；不做缺失值插补；不做统计模型选择以外的推断。
- 图注中的统计量来自所给数据；p 值使用标准库实现的 t/F/卡方/正态近似（Mann-Whitney 在 n1+n2≤20 且无结时用精确 U 分布，否则带结校正的正态近似）。小样本或非随机抽样下显著性只作描述性参考。
- 纯 SVG 渲染器的 violin 为基于分位数的近似轮廓（不是完整 KDE）；SVG 文本不转曲，查看端需有相应字体；SVG 兜底不产出 PNG/PDF。
- 单位、检验选择、分组顺序等任务语义由规格决定；规格未覆盖时，自动模式只做保守推断并在 `uncertainty` 声明。
- 未在正式平台隐藏案例上运行过；本地验证使用的是自造合成数据（见 `SUBMISSION.md` 的“好效果”）。

## 维护

- 版本常量在 `scripts/viz_engine.py`（`VERSION = "1.0.0"`）。
- 修改规格字段时，同时更新 `SKILL.md` 与 `examples/spec_reference.md`，并跑四个 `--self-test` 与一次完整流水线（见 `SUBMISSION.md` 的验证步骤）。
