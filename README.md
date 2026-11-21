# 信用卡欺诈监测 Agent

基于 Flask 的本地 Web 应用，使用 P0–P3 业务规则判定信用卡交易风险，可选接入 OpenAI 兼容大模型辅助评分。输出风险分、风险等级、命中规则、处置建议和标签。

## 快速启动

在项目目录执行：

```bash
python -m pip install -r requirements.txt
python web_app.py
```

打开 http://127.0.0.1:8000 。自定义端口使用 `python web_app.py --port 8080`。

## 主要功能

- **风险总览**：查看风险分布，搜索、筛选交易，查看命中依据并导出 CSV。
- **单笔判定**：载入样本或手动填写交易，支持自定义字段。
- **批量判定**：判定内置样本，或上传 Excel / CSV / TXT 文件。上传交易按 ID 保存，相同 ID 更新，同一文件最后一行生效，重启后保留。
- **模型与记录**：选择模型，查看判定与规则自适配记录。
- **规则管理**：修改阈值、启停或重命名规则，保存后生效。
- **模型评估**：分别展示内置基准回测和上传文件参考一致率。
- **Live Context**：单笔、批量和文件导入判定时，实时查看各批实际模型消息、上下文文件、参考案例编辑前后对照和规则执行过程；支持自动整理、每次整理和仅观察模式。

## CLM 上下文管理

页面顶部展开 **Live Context · Agent 实时上下文**，选择上下文策略后照常发起判定。
默认自动模式在估算预算达到 75% 时调用当前模型选择需要保留的参考案例；
“每次整理”会额外调用模型，可直接观察上下文编辑；“仅观察”展示完整原始参考材料。
本地规则模式和缓存命中也有执行记录，但不会伪造模型输入。

管理预算在 `config/context_config.json` 配置，默认 24,000 估算 tokens，预留 2,048。
交易、规则和输出契约固定保留，模型只可选择原有案例，不能改写其参考分数或标签。
上下文无法在预算内使用时回退本地引擎。Token 数是估算值，应按实际后端模型窗口配置。

集成使用 facebookresearch/context-language-models 的上下文序列化/读回和预算门控组件，
搭配本项目的受约束参考案例编辑适配器，不包含 Harbor、任意 bash 执行或 RL 训练。
上游组件采用 **CC BY-NC 4.0（署名、非商业性使用）**；来源、版本和完整许可证见
`agent/vendor/clm/`。接入范围、接口、生命周期与验证方式详见
[上下文管理与实时展示](docs/live-context.md)。

## 大模型配置（可选）

编辑 `config/llm_config.json`，在 `models` 中配置模型的 `base_url`、`model` 和 `api_key`，随后在页面“模型与记录”中刷新模型列表、选择并保存。

- 多个模型可共用顶层 `api_key`；也支持环境变量 `LLM_API_KEY`。配置文件没有模型时，可通过 `LLM_BASE_URL`、`LLM_MODEL` 配置连接。
- 模型可通过 `api_key_env` 指定独立密钥环境变量，例如 ModelScope 使用 `MODELSCOPE_API_KEY`。
  本机也可在 Git 忽略的 `config/llm_secrets.local.json` 保存 `{ "模型配置名": "密钥" }`；
  读取顺序为模型显式 `api_key`、模型指定环境变量、本机同名密钥、顶层共享密钥、原有兜底。
  共享仓库中的模型配置不需要包含真实密钥。
- 选择“默认（原始规则引擎）”时不调用大模型、不触发规则自适配；模型配置缺失或调用失败时回退本地参考评分与规则判定。
- 大模型提供参考评分和独立参考意见，最终结果由规则引擎生成。自适配仅在本批参考一致率改善且原 72 条样本回归不退步时保存参数，变更记入 `rules.md`。

## 命令行

```bash
python main.py                         # 判定内置样本
python main.py llm --file 输入文件.json  # 模型辅助判定，支持 JSON / CSV / XLSX / TXT
python evaluate.py                     # 生成评估报告
```

结果默认写入 `output/`；使用 `--help` 查看数据路径、规则配置和输出目录等选项。

## 项目结构

| 路径 | 用途 |
| --- | --- |
| `web_app.py` | Web 服务入口 |
| `main.py` / `evaluate.py` | 命令行判定与评估 |
| `agent/` | 数据解析、评分、规则判定和自适配 |
| `config/` | 规则与模型配置 |
| `data/` | 内置 Excel 样本与运行时 SQLite 数据库 |
| `templates/` / `static/` | 页面模板、样式和交互 |
| `rules.md` | 规则变更记录 |
| `tests/` | 自动化测试 |

## 评估与详细说明

内置 72 条模拟样本用于参考评分和回归保护。评估页使用本地规则计算，一致率不代表所选大模型的实测准确率；上传数据缺少有效参考值时不计入对应指标的分母。

- [参考评分与判定流程](docs/known-sample-reference.md)
- [批量自适配](docs/batch-adaptation.md)
- [评估口径](docs/model-evaluation.md)
- [风险总览与上传数据](docs/dashboard-overview.md)
- [单笔输入说明](docs/single-assessment-inputs.md)
- [界面样式](docs/banking-style.md)
- [技术修补记录](docs/agent-repairs-2026-11-07.md)

## 符号回归字段分析

单笔判定显示 SR 公式分数和主要字段的影响。批量判定汇总本批字段影响，并提供逐笔计算明细。「SR 字段分析」页面展示公式及测试集表现。配置可用的大模型后，单笔和批量结果可自动生成一段解读。

分支附有使用 372 笔模拟交易拟合和评估的公式，训练、验证和测试分别使用 272、50 和 50 笔。重新搜索公式时，安装离线依赖并运行训练脚本。

```bash
python -m pip install -r requirements-sr.txt
python scripts/sr_experiment.py
```

[数据划分、字段移除对照和规则回放](docs/sr-agent-evolution.md)
