# 图件规格（spec.json）参考

`viz_pipeline.py --spec` 读取一个 JSON 对象。所有字段都经由 `viz_engine.normalize_spec` 校验；写错时会给出明确的 `SpecError`（随后流水线回退到自动选图，状态变为 `partial`）。本文件是字段与行为参考，示例均为**示例**。

## 顶层字段

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `case_id` | string | 来自 case.json | 可省略；`--case-id` 优先 |
| `language` | `"en"`/`"zh"` | 按任务文本是否中文推断 | 影响图注语言、直方图/柱状图等通用轴标目；列名保持原样 |
| `width` | `"single"`/`"double"` | `single` | 3.5 in / 7.2 in；`--width` 可覆盖 |
| `dpi` | int | 300 | PNG 分辨率；`--dpi` 可覆盖 |
| `formats` | list | `["svg","png","pdf"]` | 顺序无关，仅接受这三种；`--formats` 可覆盖 |
| `units` | object | `{}` | 列名 → 单位；可来自任务/数据字典/自动推断；也接受 `case.json` 的 `data_dictionary`/`units` |
| `figures` | list | 必填 | 至少 1 个、最多 12 个图件定义 |
| `table` | string | 自动 | 可选：多表时指定默认表 |

## 数据源

每个图件（或 composite 的每个 panel）可写：

```json
"data": {"source": "clinical.csv"}
"data": {"source": "concrete.sqlite", "table": "concrete_data"}
"data": {"source": "concrete.sqlite", "sql": "SELECT * FROM concrete_data WHERE age >= 7"}
"data": {"source": "samples.xlsx", "sheet": "sheet1"}
"data": "clinical.csv"
```

- 省略 `data` 时使用自动选中的表（优先任务文本提到的表名/文件名，其次列数多、样本量适中的表）。
- SQLite 的 `sql` 必须是单条 `SELECT`/`WITH` 语句。
- `.xls` 旧二进制不支持（报错并记录）；`.xlsx` 由标准库解析。
- JSON 数据支持记录数组、`{"data"/"rows"/"records"/"items": [...]}`、列字典（`{"a":[...],"b":[...]}`）。

## 图型字段

| chart | 必需 | 可选（常用） | 说明 |
|---|---|---|---|
| `box` | `y` | `x`, `hue`, `show_points`, `significance`, `test`, `log_y`, `order`, `hue_order`, `jitter` | 箱线 + 可选个体点；`x` 缺省时画单组；`hue` 做分组并列 |
| `violin` | `y` | 同 `box` | 小提琴（matplotlib 完整 KDE；SVG 兜底为分位数近似轮廓），内含细箱线 |
| `strip` | `y` | `x`, `hue`, `log_y` | 个体观测条带图（自动叠点，永远显示点） |
| `bar` | `x` + `y` 或 `agg:"count"` | `agg`（`mean`/`median`/`sum`/`count`，默认 `mean`）、`error`（`sd`/`sem`/`ci95`/`none`，默认 `sd`）、`hue`、`show_points`、`annotate_values`、`significance`、`test`、`log_y` | 轴从 0 起（对数轴除外）；`error` 仅对 `agg=mean` 计算；`sum`/`count` 自动无误差 |
| `hist` | `x` | `hue`, `bins`（int 或 `"auto"`）、`density`、`log_y`、`hue_order` | 共享分箱边界；有 `hue` 时强制密度归一化并画阶梯线 + 各组中位数虚线；`log_x` 不支持（记入说明） |
| `scatter` | `x`, `y` | `hue`、`regression`（默认 true）、`hue_continuous`、`log_x`, `log_y`, `alpha`, `annotate_r` | `hue` 为数值且水平 >8 或 `hue_continuous:true` 时用连续色标 + colorbar；否则类别用颜色+形状双编码；回归为总体 OLS + 95% CI 均值带 |
| `line` | `x`, `y` | `hue`, `error`（默认 `sem`；`sd`/`ci95`/`none`）, `log_x`, `log_y`, `hue_order` | `x` 为数值或日期；同一 x 有重复时画均值 + 误差带并在图注说明；日期轴自动格式化刻度 |
| `corr` | （无；至少 2 个数值列） | `columns`, `method`（`pearson` 默认 / `spearman`）、`annotate_values` | 成对完整观测；色标固定 `[-1,1]`；>12 变量默认不写单元格数字（数值仍在 `stats/summary.json`） |
| `heatmap` | `x`, `y`, `z` | `agg`（`mean`/`median`/`sum`/`count`，默认 `mean`）、`annotate_values`、`order`, `y_order` | 分类×分类的聚合热图；色标范围 = 单元格最小/最大值；空格子为浅灰 |
| `composite` | `panels` | `layout: [rows, cols]` 或 `"2x2"`、`title`、`caption` | 面板各自一个图型（不能嵌套 composite）；id 自动 a/b/c…；面板标题 = `"<字母>  <panel_title>"` |

每个图型都可写：

| 字段 | 说明 |
|---|---|
| `id` | 输出文件名与图号；默认 `fig1`、`fig2`…；同一规格内必须唯一 |
| `title` | 图内标题（可省略；图注已含说明）。过长会按面板宽度自动换行 |
| `xlabel`, `ylabel` | 覆盖默认轴标目（默认 = 列名 + 单位）；给出后不再自动加单位 |
| `caption` | 覆盖自动生成的英文图注主体（仍会追加 n/来源句与显著性句）；中文可用 `caption_zh` 单独覆盖 |
| `panel_title` | composite 面板标题 |
| `significance` | `none`（默认）/`pairwise`/`auto`（同 pairwise）；`true` 等价 pairwise；`false` 等价 none |
| `test` | `auto`（默认；每组 n≥30 且 |偏度|≤1 用 Welch t，否则 Mann-Whitney U）/`welch_t`/`mann_whitney`/`anova`/`kruskal_wallis` |
| `show_points` | `true`/`false`/`"auto"`；auto：箱线/小提琴 n≤400 或最小分组 n<10 时叠点，strip 恒显示，柱状最大组 n≤30 时叠点 |
| `order` | 分类 x 轴顺序（箱线/柱状/热图/直方图 hue 的顺序；`hue_order` 控制 hue） |
| `log_x`, `log_y` | 对数轴；仅对 >0 的值有效，非正值会从该图排除并记录；`bar` 的对数轴以轴下界为柱底，图注会说明；`box/violin/strip` 支持 `log_y`，`hist` 支持 `log_y`，`scatter/line` 支持两者 |
| `bins` | 直方图分箱数；`"auto"` 用 Freedman-Diaconis（n 小则 sqrt 规则），范围 1–200 |
| `error` | `sd`/`sem`/`ci95`/`none`；`ci95` 使用 t 临界值（n≥2）；误差带/误差线的定义写入图注 |
| `annotate_values` | 柱状默认在柱数 ≤16 时显示数值标签；热图默认在单元格 ≤144 时显示；`corr` 通常按变量数自动决定 |
| `hue` | 分类列（≤8 个水平，否则报错并建议拆图）；数值列在 scatter 中可作为连续颜色（>8 个不同值或 `hue_continuous:true`） |
| `data` | 见上节；可放在顶层以给所有图件共享默认值 |

## 字段行为细节

- **列名解析**：先精确匹配，再忽略大小写，再把空格/下划线/连字符等归一化后匹配；找不到会在错误中列出可用列名。
- **数值列**：箱线/柱状/散点/折线/热图的必需数值列会检查所有非缺失值是否可解析为数值；低基数整数列（如 `class` 1/2/3）按分类处理，但像 `age`/`time`/`score` 这类名字的数值列保持数值。
- **高基数整数分组**：`box/bar` 的 `x` 若为数值列且水平 ≤30，会自动按数值排序作为分组；>30 报错（建议用散点/直方图或更粗的分组）。
- **缺失处理**：每个图只使用它所需列的 complete cases（listwise），排除行数与涉及列写入图注、`stats` 与 `result.json.uncertainty`；不做插补；重复行保留并计数。
- **单位**：`units` 中找不到单位时，轴标目用原始列名，并在 `result.json.uncertainty` 写明“no unit was supplied for column ...”。
- **分类色盲/灰度**：Okabe-Ito 调色板 + 冗余编码（箱线/柱状纹理、散点标记形状、折线线型/标记、直方图线型）；`checks` 里记录颜色亮度差与冗余方式。连续色标用 viridis/RdBu_r。
- **显著性与 n**：`significance` 只在 2–8 个 x 分组、无 hue 时计算；两两比较用 Holm 校正；只画校正后 p<0.05 的比较（最多 12 条，按 p 排序）；图注写明检验、校正与星号定义；整体检验写入图注与 `stats`。若某组 n<2，该对跳过并记录。
- **面板布局**：composite 默认 `_auto_layout`（单栏多面板纵向堆叠；双栏 2 面板并排、3 面板一行、4 面板 2×2）；含 >6 变量的相关矩阵时默认改为每面板独占一行以保证可读；也可显式给 `layout`。
- **长变量名**：`corr`/`heatmap` 的刻度会按 `_display_label` 在 `_`/空格处换行，极端窄面板下会截断显示；完整名称在 `stats/summary.json` 与 `data_summary.columns` 中。

## 示例（示例，不是正式案例结果）

两面板：箱线 + 散点

```json
{
  "language": "en",
  "width": "double",
  "figures": [
    {
      "id": "fig1",
      "chart": "composite",
      "layout": [1, 2],
      "panels": [
        {"chart": "box", "x": "species", "y": "petal_length", "show_points": true,
         "panel_title": "Petal length by species"},
        {"chart": "scatter", "x": "petal_width", "y": "petal_length", "hue": "species",
         "regression": true, "panel_title": "Petal length vs petal width"}
      ]
    }
  ]
}
```

带误差线的柱状 + 显著性（df 为数据列，`group` 为分组列）：

```json
{
  "units": {"response": "mg/L"},
  "figures": [
    {"id": "fig1", "chart": "bar", "x": "group", "y": "response", "agg": "mean",
     "error": "sem", "show_points": true, "significance": "pairwise", "annotate_values": true}
  ]
}
```

相关热图（指定列与 Spearman）：

```json
{
  "width": "double",
  "figures": [
    {"id": "fig1", "chart": "corr", "method": "spearman",
     "columns": ["x1", "x2", "x3", "x4", "x5", "x6"]}
  ]
}
```

日期折线 + 误差带：

```json
{
  "figures": [
    {"id": "fig1", "chart": "line", "x": "date", "y": "value", "hue": "group",
     "error": "sem"}
  ]
}
```

SQLite 多表 + 过滤：

```json
{
  "table": "concrete_data",
  "figures": [
    {"id": "fig1", "chart": "scatter", "x": "cement",
     "y": "concrete_compressive_strength",
     "data": {"source": "concrete.sqlite", "sql": "SELECT * FROM concrete_data WHERE age >= 7"},
     "regression": true}
  ]
}
```

## 常见报错与处置

| 报错（摘要） | 原因 | 处置 |
|---|---|---|
| `column 'X' not found in ...; available columns: [...]` | 列名写错/表选错 | 用 `/app/work/inspect.json` 的列名重写；注意大小写与下划线 |
| `'y' is required for chart 'box'` | 缺少必需字段 | 补字段；`bar` 可改用 `agg:"count"` 而不写 `y` |
| `x 'X' must be numeric; found non-numeric value ...` | 把文本列当数值列 | 换数值列；若该列本应是分组，放到 `x`/`hue`（箱线/柱状）或改用分类图 |
| `line chart x 'X' is categorical` | 折线 x 是分类 | 用 `bar`/`box`，或提供数值/日期列 |
| `hue 'X' has N levels (> 8)` | 类别过多 | 拆分面板、合并类别或改用连续颜色散点 |
| `corr needs at least 2 numeric columns` | 相关图列不足 | 提供 `columns` 或换图型 |
| `spec validation failed ... falling back to automatic chart selection` | 以上任一错误 | 修正规格重跑；不要接受状态为 `partial` 的回退图作为最终结果 |
| `could not read spec ...` | JSON 语法错误/路径错 | 修 JSON；`--spec` 用绝对路径更稳 |
