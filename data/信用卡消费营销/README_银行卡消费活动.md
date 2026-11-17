# Step1 输出 JSON 字段说明

本文档专门说明当前 Step1 目录下各个输出 JSON 文件中的字段含义，包括：

- `overall.json`
- `overall_partition.json`
- `qudao.json`
- `kehu_tier.json`
- `kehu_generation.json`
- `kehu_lifecycle.json`
- `kehu_cust_group.json`
- `kehu_amt_area.json`
- `hangye_kaji.json`
- `hangye_bk.json`
- `cross_industry_comparison_stats.json`
- `all_in_one.json`

说明原则：

- 只解释当前实际输出中的字段。
- 字段名以当前 JSON 产物为准。
- 百分比字段如果是字符串，例如 `"7.53%"`，表示已经格式化后的百分数。
- 百分比字段如果是数值，例如 `24.502`，表示百分比数值本身，即 `24.502%`，不是 `0.24502`。

## 1. overall.json

### 顶层字段

- `analysis_period`：整体分析周期信息。
- `metrics`：整体核心指标数组。

### analysis_period

- `current`：当前分析期，例如 `2026年1月`。
- `previous_chain`：环比对比期，例如 `2025年12月`。
- `previous_year`：同比对比期，例如 `2025年1月`。

### metrics

`metrics` 是一个指标数组，每个对象代表一个整体指标。

通用字段：

- `name`：指标名称。
- `formula`：指标公式说明。不是每个指标都有。
- `current`：当前期数值。
- `previous_chain`：环比期数值。
- `previous_year`：同比期数值。
- `chain_growth_rate`：环比增长率，格式化后的百分数字符串。
- `yoy_growth_rate`：同比增长率，格式化后的百分数字符串。

常见指标项：

- `交易总额`：消费总金额。
- `有交易客户数`：至少发生 1 次交易的去重客户数。
- `户均交易金额`：`交易总额 / 有交易客户数`。
- `笔均交易金额`：`交易总额 / 交易笔数`。
- `户均交易频次`：`交易笔数 / 有交易客户数`。

## 1.1 overall_partition.json

### 顶层字段

- `analysis_period`：分组分析周期信息。
- `partitions`：按消费分组拆分后的统计结果数组。

### analysis_period

- `current`：当前分析期，例如 `2026年1月`。
- `previous_chain`：环比对比期，例如 `2025年12月`。
- `previous_year`：同比对比期，例如 `2025年1月`。

### partitions

每个对象代表一个消费分组，目前固定包含 4 组：`overall`、`bk`、`kaji`、`else`。

- `channel`：分组编码。
- `channel_label`：分组中文名称，例如 `总体`、`绑卡消费`、`卡基消费`、`其他`。
- `current_period`：当前分析期标签，例如 `2026年1月`。
- `current_amt`：当前期交易总额。
- `amt_chain_growth_rate`：交易总额环比增长率，格式化后的百分数字符串。
- `amt_yoy_growth_rate`：交易总额同比增长率，格式化后的百分数字符串。
- `current_tx_cnt`：当前期总交易数。
- `tx_cnt_chain_growth_rate`：总交易数环比增长率，格式化后的百分数字符串。
- `tx_cnt_yoy_growth_rate`：总交易数同比增长率，格式化后的百分数字符串。

### 计算口径

- `current_amt` 直接取当前期对应分组的 `sum_tx_amt`。
- `current_tx_cnt` 直接取当前期对应分组的 `sum_tx_cnt`。
- `amt_chain_growth_rate = (当前期交易总额 - 上月交易总额) / 上月交易总额`
- `amt_yoy_growth_rate = (当前期交易总额 - 去年同月交易总额) / 去年同月交易总额`
- `tx_cnt_chain_growth_rate = (当前期总交易数 - 上月总交易数) / 上月总交易数`
- `tx_cnt_yoy_growth_rate = (当前期总交易数 - 去年同月总交易数) / 去年同月总交易数`

### 输入口径说明

- 当前期、环比期、同比期分别来自三份 CSV：`overall_partition.csv`、`overall_partition_previous_chain.csv`、`overall_partition_previous_year.csv`。
- 每份 CSV 当前至少包含 `channel`、`sum_tx_cnt`、`sum_tx_amt` 三列。
- 如果输入中未提供 `overall` 行，脚本会自动将 `bk`、`kaji`、`else` 三组汇总生成 `overall`。

## 2. qudao.json

### 顶层字段

- `analysis_context`：分析上下文信息。
- `channel_metrics`：渠道指标数组。

### analysis_context.period

- `current`：当前分析期。
- `previous_chain`：环比对比期，通常带 `（环比）`。
- `previous_year`：同比对比期，通常带 `（同比）`。

### channel_metrics

每个对象代表一个渠道。

- `channel_name`：渠道名称，例如微信、支付宝、抖音。
- `current_money`：当前期渠道交易金额。
- `last_month_money`：上月渠道交易金额。
- `last_year_money`：去年同月渠道交易金额。
- `chain_growth_rate`：环比增长率，即 `(current_money - last_month_money) / last_month_money`。
- `yoy_growth_rate`：同比增长率，即 `(current_money - last_year_money) / last_year_money`。
- `current_share`：当前期该渠道占比，单位是百分数值。
- `previous_year_share`：去年同月该渠道占比，单位是百分数值。

## 3. kehu_*.json

客户维度当前按 5 份拆分 JSON 输出：

- `kehu_tier.json`
- `kehu_generation.json`
- `kehu_lifecycle.json`
- `kehu_cust_group.json`
- `kehu_amt_area.json`

这些文件分别只包含对应维度的数据块；`all_in_one.json` 会把这些数据块重新扁平合并到统一结构中。

### 通用分析期字段

- `analysis_period_current`：当前分析期。
- `analysis_period_previous_chain`：环比对比期。
- `analysis_period_previous_year`：同比对比期。

### cross 行业同环比增强字段

执行 `enrich_kehu_json_with_cross_industry_stats.py` 后，客户维度各数组项会额外补充以下字段。筛选逻辑基于同一分组下的行业交叉表，先过滤 `|sum_tx_amt_diff| < 10000` 或 `|cnt_cino_diff| < 100` 的干扰行，再分别取交易笔数增长率最高 / 最低的前 3 个行业。

- `top_transaction_growth_industry_mom`：环比交易笔数增长率最高的前 3 个行业，按逗号拼接。
- `top_transaction_decline_industry_mom`：环比交易笔数下降最明显的前 3 个行业，按逗号拼接。
- `top_transaction_growth_industry_yoy`：同比交易笔数增长率最高的前 3 个行业，按逗号拼接。
- `top_transaction_decline_industry_yoy`：同比交易笔数下降最明显的前 3 个行业，按逗号拼接。
- `top_transaction_growth_rate_mom`：与 `top_transaction_growth_industry_mom` 对应的前 3 个环比交易笔数增长率，按 Top3 顺序输出，格式为保留 2 位小数的字符串列表。
- `top_transaction_decline_rate_mom`：与 `top_transaction_decline_industry_mom` 对应的前 3 个环比交易笔数增长率，按 Top3 顺序输出，格式为保留 2 位小数的字符串列表。
- `top_transaction_growth_rate_yoy`：与 `top_transaction_growth_industry_yoy` 对应的前 3 个同比交易笔数增长率，按 Top3 顺序输出，格式为保留 2 位小数的字符串列表。
- `top_transaction_decline_rate_yoy`：与 `top_transaction_decline_industry_yoy` 对应的前 3 个同比交易笔数增长率，按 Top3 顺序输出，格式为保留 2 位小数的字符串列表。

### 3.1 tier_consumption_trend

该数组位于 `kehu_tier.json` 中。每个对象代表一个客户等级，例如 `M1` 到 `M7+`。

- `tier`：客户等级名称。
- `gmv_current`：当前期消费金额。
- `gmv_last_month`：上月消费金额。
- `gmv_previous_year`：去年同月消费金额。
- `gmv_mom_pct`：消费金额环比增速，数值型百分比。
- `gmv_yoy_pct`：消费金额同比增速，数值型百分比。
- `active_users_current`：当前期活跃客户数。
- `active_users_last_month`：上月活跃客户数。
- `active_users_previous_year`：去年同月活跃客户数。
- `active_users_mom_pct`：活跃客户数环比增速。
- `active_users_yoy_pct`：活跃客户数同比增速。

### 3.2 generation_consumption_trend_description

- 该字段位于 `kehu_generation.json` 中。
- 对年龄段数据的解释性文案。

### 3.3 generation_consumption_trend

该数组位于 `kehu_generation.json` 中。每个对象代表一个年龄段或代际分组。

- `generation`：年龄段名称，例如 `80后 (1980-1989)`。
- `gmv_mom_pct`：该年龄段消费金额环比增速。
- `gmv_yoy_pct`：该年龄段消费金额同比增速。
- `active_users_mom_pct`：该年龄段活跃客户数环比增速。
- `active_users_yoy_pct`：该年龄段活跃客户数同比增速。

### 3.4 customer_lifecycle_analysis_description

- 该字段位于 `kehu_lifecycle.json` 中。
- 对新客 / 老客分析的解释性文案。

### 3.5 customer_lifecycle_analysis

该数组位于 `kehu_lifecycle.json` 中。每个对象代表一个生命周期分组，一般是 `新客` 或 `老客`。

- `customer_type`：客户类型。
- `avg_trans_amount_current`：当前期平均消费额或该类客户的当期金额指标。
- `avg_trans_amount_last_month`：上月对应金额指标。
- `avg_trans_amount_previous_year`：去年同月对应金额指标。
- `avg_trans_amount_mom_pct`：金额指标环比增速。
- `avg_trans_amount_yoy_pct`：金额指标同比增速。
- `avg_active_users_current`：当前期平均活跃人数或对应活跃指标。
- `avg_active_users_last_month`：上月对应活跃指标。
- `avg_active_users_previous_year`：去年同月对应活跃指标。
- `avg_active_users_mom_pct`：活跃指标环比增速。
- `avg_active_users_yoy_pct`：活跃指标同比增速。

### 3.6 customer_group_consumption_trend_description

- 该字段位于 `kehu_cust_group.json` 中。
- 对客群趋势数据的解释性文案。

### 3.7 customer_group_consumption_trend

该数组位于 `kehu_cust_group.json` 中。每个对象代表一个客群标签，例如 `1.已有卡`、`2.预审批`。

- `customer_group`：客群名称。
- `transaction_count_current`：当前期交易笔数。
- `transaction_count_last_month`：上月交易笔数。
- `transaction_count_previous_year`：去年同月交易笔数。
- `transaction_count_mom_pct`：交易笔数环比增速。
- `transaction_count_yoy_pct`：交易笔数同比增速。
- `gmv_current`：当前期消费金额。
- `gmv_last_month`：上月消费金额。
- `gmv_previous_year`：去年同月消费金额。
- `gmv_mom_pct`：消费金额环比增速。
- `gmv_yoy_pct`：消费金额同比增速。
- `active_users_current`：当前期活跃客户数。
- `active_users_last_month`：上月活跃客户数。
- `active_users_previous_year`：去年同月活跃客户数。
- `active_users_mom_pct`：活跃客户数环比增速。
- `active_users_yoy_pct`：活跃客户数同比增速。

### 3.8 amount_area_consumption_trend_description

- 该字段位于 `kehu_amt_area.json` 中。
- 对交易金额区间趋势数据的解释性文案。

### 3.9 amount_area_consumption_trend

该数组位于 `kehu_amt_area.json` 中。每个对象代表一个交易金额区间。

- `amount_area`：金额区间名称。
- `transaction_count_current`：当前期交易笔数。
- `transaction_count_last_month`：上月交易笔数。
- `transaction_count_previous_year`：去年同月交易笔数。
- `transaction_count_mom_pct`：交易笔数环比增速。
- `transaction_count_yoy_pct`：交易笔数同比增速。
- `gmv_current`：当前期消费金额。
- `gmv_last_month`：上月消费金额。
- `gmv_previous_year`：去年同月消费金额。
- `gmv_mom_pct`：消费金额环比增速。
- `gmv_yoy_pct`：消费金额同比增速。
- `active_users_current`：当前期活跃客户数。
- `active_users_last_month`：上月活跃客户数。
- `active_users_previous_year`：去年同月活跃客户数。
- `active_users_mom_pct`：活跃客户数环比增速。
- `active_users_yoy_pct`：活跃客户数同比增速。

## 4. hangye_kaji.json / hangye_bk.json

这两个文件结构一致，区别只在于场景：

- `hangye_kaji.json`：卡基场景行业数据。
- `hangye_bk.json`：绑卡场景行业数据。

### 顶层字段

- `analysis_context`：分析上下文信息。
- `industry_metrics`：行业指标数组。

### analysis_context.period

- `current`：当前分析期。
- `previous_chain`：环比对比期，通常带 `（环比）`。
- `previous_year`：同比对比期，通常带 `（同比）`。

### industry_metrics

每个对象代表一个行业。

- `industry_name`：行业名称，例如餐饮类、超市类、一般服务类。
- `belong_to_class2`：所属二级父类。为空表示顶层行业；有值时表示当前行业归属的父类行业。
- `current_money`：当前期该行业消费金额。
- `last_month_money`：上月该行业消费金额。
- `last_year_money`：去年同月该行业消费金额。
- `chain_growth_amount`：环比增长额，即 `current_money - last_month_money`。
- `growth_amount`：同比增长额，即 `current_money - last_year_money`。
- `chain_growth_rate`：环比增长率，格式化后的百分数字符串。
- `yoy_growth_rate`：同比增长率，格式化后的百分数字符串。
- `current_share`：当前期该行业金额占整体行业总金额的比例，单位是百分数值。
- `previous_chain_share`：环比期该行业金额占环比期总金额的比例，单位是百分数值。
- `previous_year_share`：同比期该行业金额占同比期总金额的比例，单位是百分数值。
- `customer_count`：当前期该行业消费人数或客户数。
- `transaction_count`：当前期该行业交易笔数。
- `avg_amount_per_txn`：当前期笔均消费金额，直接取自输入数据中的该指标口径。
- `avg_amount_per_customer`：当前期人均消费金额，即 `current_money / customer_count`。
- `txn_per_customer`：当前期人均交易频次，即 `transaction_count / customer_count`。

当输入为合并版 multiclass 行业 CSV 时，占比相关字段的总额口径只按顶层行业汇总，避免父子行业重复累计。

## 5. cross_industry_comparison_stats.json

该文件由 `enrich_kehu_json_with_cross_industry_stats.py` 生成，用于保留每个客户分组的 cross 行业同环比 Top3 结果，方便后续 prompt、调试或报告脚本直接消费。

### 顶层字段

- `datasets`：分维度统计数组。

### datasets

每个对象代表一类客户维度统计，例如 `tier`、`amount_area`、`customer_group`、`generation`、`lifecycle`。

- `dataset`：维度名称。
- `dimension_field`：cross CSV 第一列字段名，例如 `card_level`、`amt_area`。
- `mom.group_extremes`：环比按分组汇总后的 Top3 行业结果。
- `yoy.group_extremes`：同比按分组汇总后的 Top3 行业结果。

`group_extremes` 的每个分组对象包含：

- `top_growth_industry`：增长率最高前 3 个行业的逗号拼接结果。
- `top_decline_industry`：下降率最明显前 3 个行业的逗号拼接结果。
- `top_growth_rate`：增长 Top3 对应的交易笔数增长率列表，按 Top3 顺序输出，格式为保留 2 位小数的字符串列表。
- `top_decline_rate`：下降 Top3 对应的交易笔数增长率列表，按 Top3 顺序输出，格式为保留 2 位小数的字符串列表。
- `top_growth_industries`：增长 Top3 的精简明细，仅保留 `hy_bs`、`sum_tx_cnt_growth_rate`、`sum_tx_amt_diff`、`cnt_cino_diff`。
- `top_decline_industries`：下降 Top3 的精简明细，仅保留 `hy_bs`、`sum_tx_cnt_growth_rate`、`sum_tx_amt_diff`、`cnt_cino_diff`。

## 6. all_in_one.json

`all_in_one.json` 是合并后的总 JSON，用于把几个维度的结果集中到同一个文件中。

当前建议通过独立脚本 `build_all_in_one_json.py` 生成该文件。该脚本会读取已经生成好的各个维度 JSON，再统一输出 `all_in_one.json`。

当前 `step1_json_generation_and_merge.ipynb` 最后一个汇总步骤也是直接调用这个脚本，因此本文档中的 `all_in_one.json` 含义应以该脚本当前行为为准。

### 顶层字段

- `analysis_period`：来自 `overall.json` 的整体分析周期。
- `metrics`：来自 `overall.json` 的整体指标数组。
- `overall_partition`：来自 `overall_partition.json` 的整体分组统计数组。
- `channel_metrics`：来自 `qudao.json` 的渠道指标数组。
- `tier_consumption_trend`：来自 `kehu_tier.json` 的客户等级趋势数组。
- `generation_consumption_trend_description`：来自 `kehu_generation.json` 的年龄段说明文案。
- `generation_consumption_trend`：来自 `kehu_generation.json` 的年龄段趋势数组。
- `customer_lifecycle_analysis_description`：来自 `kehu_lifecycle.json` 的新老客说明文案。
- `customer_lifecycle_analysis`：来自 `kehu_lifecycle.json` 的新老客分析数组。
- `customer_group_consumption_trend_description`：来自 `kehu_cust_group.json` 的客群趋势说明文案。
- `customer_group_consumption_trend`：来自 `kehu_cust_group.json` 的客群趋势数组。
- `amount_area_consumption_trend_description`：来自 `kehu_amt_area.json` 的金额区间趋势说明文案。
- `amount_area_consumption_trend`：来自 `kehu_amt_area.json` 的金额区间趋势数组。
- `cross_industry_comparison_stats`：来自 `cross_industry_comparison_stats.json` 的 cross 行业同环比汇总结果。
- `industry_metrics_kaji`：来自 `hangye_kaji.json` 的行业指标数组。
- `industry_metrics_bk`：来自 `hangye_bk.json` 的行业指标数组。

### 与原始 JSON 的关系

`all_in_one.json` 并不是新的计算结果，而是对多个输出文件进行字段级合并后的结果，方便后续 prompt、报告或渲染脚本统一消费。

另外，`all_in_one.json` 针对大值字段增加了展示层格式化：

- 金额类字段会按数值大小输出为带单位字符串，例如 `亿元`、`万元`、`元`
- 人数类字段会输出为带单位字符串，例如 `万人`、`人`
- 交易笔数类字段会输出为带单位字符串，例如 `亿笔`、`万笔`、`笔`

同时，`build_all_in_one_json.py` 还会对汇总后的结构做清洗：

- 删除空字符串键名
- 删除 `NaN` 值
- 删除整对象字段全部为空 / `NaN` 的空壳对象
- 对少量中文键名做拼音映射，例如 `金卡`、`黑金`、`普通卡`、`白金`
- 对部分较长英文键片段做缩写，例如 `description -> descrip`、`transaction -> transac`、`consumption -> consump`

因此，`all_in_one.json` 更适合作为展示和下游文案消费的统一输入；若需要保留原始数值类型，请继续读取对应的分维度 JSON。

因此：

- `metrics` 字段含义与 `overall.json` 完全一致。
- `overall_partition` 字段含义与 `overall_partition.json` 中的 `partitions` 完全一致。
- `channel_metrics` 字段含义与 `qudao.json` 完全一致。
- `tier_consumption_trend`、`generation_consumption_trend`、`customer_lifecycle_analysis`、`customer_group_consumption_trend`、`amount_area_consumption_trend` 等字段含义分别与对应的 `kehu_*.json` 完全一致，并保留 cross 行业 Top3 增强字段。
- `cross_industry_comparison_stats` 的字段含义与 `cross_industry_comparison_stats.json` 完全一致。
- `industry_metrics_kaji` 与 `industry_metrics_bk` 的每个对象字段含义，分别与 `hangye_kaji.json`、`hangye_bk.json` 中的 `industry_metrics` 完全一致。

### 当前 Notebook 汇总约定

当前 Notebook 在生成 `all_in_one.json` 前，会先完成以下产物：

1. `overall.json`
2. `overall_partition.json`
3. `qudao.json`
4. 5 份 `kehu_*.json`
5. `hangye_kaji.json`
6. `hangye_bk.json`
7. `cross_industry_comparison_stats.json`

因此，`all_in_one.json` 可以理解为“上述 11 份结果的展示层汇总容器”，而不是新的独立统计口径。

## 7. 使用建议

如果需要面向业务同学讲解字段，建议优先按以下顺序看：

1. 先看 `overall.json`，理解整体指标口径。
2. 再看 `qudao.json`、各个 `kehu_*.json`、`hangye_kaji.json` / `hangye_bk.json`，理解分维度分析字段。
3. 最后看 `all_in_one.json`，把它理解为“汇总容器”，而不是独立口径。
