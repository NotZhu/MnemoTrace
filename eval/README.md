# MnemoTrace 评测与复现指南

本指南面向运行评测、复核结果或发布评测记录的维护者。评测覆盖 LongMemEval_S、LoCoMo 和 PersonaMem v2，报告问答正确率、适用的检索与证据覆盖指标、各阶段时延，以及回答和裁判模型的用量与估算费用。要统计写入和嵌入费用，请在运行前[启动评测 Worker](#写入用量与费用)。

正式评测在同一次运行中比较 MnemoTrace、全文输入和原文 BM25。运行清单记录题目清单、数据版本、评测协议、模型配置和源码指纹。公开发布前，用 `export` 生成公开包，再用 `validate --for-publication` 核验包内数据、全量覆盖、逐题评分、空间清理状态和源码版本。

## 评测范围与对照组

| 对照组 | 配置值 | 回答上下文 |
| --- | --- | --- |
| MnemoTrace | `mnemotrace` | 将原始历史写入独立评测空间，按题干召回事实，并将来源映射到原始会话和发言。 |
| 全文输入 | `full-context` | 将完整历史按原文顺序送入回答模型。预检检查历史、题目、提示模板和输出余量能否放入模型窗口。 |
| 原文 BM25 | `bm25` | 按题干检索原始历史。LongMemEval_S 和 LoCoMo 按会话构造候选。PersonaMem v2 按发言组块，每块至多 512 token，同一份历史的题目复用索引。 |

同一运行中的各组共用题目清单、回答模型、提示模板、tokenizer 和评分规则。两个召回组共用候选上限 `top_k` 和回答证据预算 `evidence_tokens`，默认分别为 15 和 4,096 token。排名指标使用原始候选，证据覆盖使用实际进入回答提示的文本。

MnemoTrace 和 BM25 按原排名依次尝试装入完整候选。按实际拼接文本计算 token，含时间、精度、日程与分隔符。放不下的候选整条跳过，继续检查后续候选。全部放不下时使用空证据。全文组始终保留全部历史。答案中的 `used_candidate_ranks` 记录实际装入的候选在原始结果中的排名，从 1 开始。即使文本相同，也按排名区分来源。

评测空间显式创建为 `UTC`，校验时区和关闭的记忆衰减，保持新近度加权关闭。LongMemEval_S 使用原始问题时间。LoCoMo 缺少问题时刻，按数字编号取最后一次会话的时间作为代理，不使用答案或金标。两者按原会话时间写入。MnemoTrace、BM25 和全文组共享相同的回答问题时间。

PersonaMem v2 按原顺序写入，省略 `sent_at`、`reference_time` 和回答问题日期。产品使用实际接收时间与在线查询时钟，运行日期及批次划分仍可能影响写入裁决和时间匹配。清单的 `started_at` 记录 UTC 启动时刻，写入回执记录实际批次。续跑沿用原清单。

MnemoTrace 召回固定使用 `track_usage=false`，并在题目带有 `event_time` 时将其作为 `reference_time` 传入。缺少时区的原始日期按 UTC 解释。LoCoMo 日期使用固定的英文月份和 `AM/PM` 规则解析。PersonaMem v2 的召回只接收题干，回答阶段按固定顺序提供四个选项。历史中的 `system` 消息以 `[system]` 标记写入 MnemoTrace。

## 快速开始

1. 从仓库根目录用 uv 安装评测依赖。评测依赖通过独立的 `eval` 依赖组安装，Python 版本以 [仓库版本配置](../.python-version) 为准。

   ```sh
   uv sync --locked --group eval
   ```

2. 将示例 TOML 复制到 `.artifacts/longmemeval.toml`。准备锁定的数据文件，填写实际服务、模型和服务版本。设置或更换 `reader.model` 时，同时将 `reader.context_tokens` 设为该服务提供的上下文窗口，并核对 `reader.tokenizer` 是否适用于该回答模型。 [配置模板](longmemeval.example.toml) · [配置项](#基准与运行配置)

   `data_dir` 相对于配置文件解析。例如，将数据放在 `.artifacts/eval-data/longmemeval-s` 时，复制后的配置应填写 `data_dir = "eval-data/longmemeval-s"`。配置顶层的 `question_ids` 可指定少量真实题目 ID 供试跑。 [数据锁](benchmarks/dataset-lock.json)

3. 预检后运行。`prepare` 校验数据、选题和输入预算，并输出选题清单。`run` 访问已配置的评测服务，运行前按仓库规则确认真实模型调用或付费评测的授权。 [仓库评测规则](../AGENTS.md#验证与评测)

   ```sh
   uv run --locked python -m eval prepare --config .artifacts/longmemeval.toml
   uv run --locked python -m eval run --config .artifacts/longmemeval.toml
   ```

`run` 打印 `run_dir`，格式为 `.artifacts/eval/<run_id>`。运行完成后在运行目录查看 `report.json`。需要逐题记录时执行下文的 `report` 命令。

## 基准与运行配置

MnemoTrace 在每个独立评测空间中按历史会话序号生成 `session-1`、`session-2` 等标识，首次写入自动建会话。同一会话的所有批次复用标识，各批使用独立幂等键。请求大小预检包含会话标识和 JSON 包装。

| 基准 | `benchmark` | 全量题数 | `data_dir` 下的输入 | 问答评分 |
| --- | --- | ---: | --- | --- |
| LongMemEval_S | `longmemeval-s` | 500 | `longmemeval_s_cleaned.json` | [上游裁判模板](benchmarks/longmemeval-judge.json)，由裁判模型返回 `yes` 或 `no`。 [数据来源](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned) |
| LoCoMo | `locomo` | 1,986 | `locomo10.json`，对应上游 `data/` 下的文件 | 本仓库的语义裁判提示，由裁判模型返回 `yes` 或 `no`。 [数据来源](https://github.com/snap-research/locomo) |
| PersonaMem v2 | `personamem-v2` | 5,000 | `benchmark/text/benchmark.csv` 和数据锁中 `data/chat_history_32k/` 下的历史文件 | 按选项字母计分，裁判配置可省略。 [数据来源](https://huggingface.co/datasets/bowen-upenn/PersonaMem-v2) |

按数据锁中的 revision 获取文件，保留锁文件中的相对路径。加载器校验文件散列、完整题量和题目 ID 唯一性，随后按 `question_ids` 选题。全量运行省略 `question_ids`。 [数据锁](benchmarks/dataset-lock.json) · [数据加载器](benchmarks/data.py)

| 配置 | 填写要求 |
| --- | --- |
| `[reader]` | 填写回答端点、模型版本和输出上限。`reader.context_tokens` 记录回答模型上下文窗口。 |
| `reader.tokenizer` | 默认 `deepseek-v4.1-flash`，也可填写 tiktoken 支持的编码名。本地证据选择、回答上下文预算和 PersonaMem v2 的 BM25 候选切块使用同一编码。 |
| `[judge]` | LongMemEval_S 和 LoCoMo 必须配置。LongMemEval 示例使用 `gpt-4o-2024-08-06`。更换裁判时，报告记录实际返回的模型名和所用的上游模板。 |
| `[mnemotrace]` | 选用 MnemoTrace 时填写评测服务地址、镜像或代码版本，以及抽取、决策（`decision_model`）和嵌入模型版本。使用独立评测账号，服务需提供 `GET /v1/me`。 |
| `mnemotrace.rerank` | 必填布尔值。关闭时填写 `false` 并省略 `rerank_model`。开启时填写 `true` 和不含空白的 `rerank_model` 模型标识。每次召回显式传递开关，服务端负责装配模型。 |
| `history_concurrency` | MnemoTrace 同时写入和召回的历史数，默认 1。共享一份历史的题目使用同一个空间，按原顺序写完历史再逐题召回。 |
| `answer_score_concurrency` | 同时执行答评的题数，默认 2。每个任务先回答并保存答案，再评分。 |
| `answer_score_queue_capacity` | 等待答评的题数，默认 10。每份历史先提交已返回的召回结果，队列满时等待空位再派发答评。 |
| `write_timeout_seconds` | 单个已受理写入任务的本地轮询预算，默认 240 秒。剩余预算用于限制休眠和各 HTTP 传输阶段的超时，评测只采纳截止前取得的响应。同步请求返回后检查是否到期，远端任务仍可能继续。 |
| 凭据与价格 | 用 `key_env` 指定读取凭据的环境变量。回答和裁判模型的 `input_usd_per_million` 和 `output_usd_per_million` 须同时填写或同时省略。价格单位为美元/百万 token，省略时费用未知，零表示免费。 |
| 写入价格 | `[mnemotrace]` 的 `write_input_usd_per_million` 和 `write_output_usd_per_million` 成对填写或省略。`decision_input_usd_per_million` 与 `embedding_input_usd_per_million` 各自独立设置。仅在确认免费时填 0。价格须为有限非负数，随运行清单冻结。 |

### 重排控制与复核

在同一服务上对照两种策略时，分别创建运行。关闭模型重排后仍按现有召回规则计算时间信号。开启时可在 `[mnemotrace]` 中填写以下设置，模型名换成实际部署版本。

```toml
rerank = true
rerank_model = "BAAI/bge-reranker-v2-m3"
```

清单和报告的 `settings.mnemotrace` 记录配置声明。服务端的 [召回响应](../docs/reference/http-api.md#召回选项) 只能确认是否实际重排，无法独立证明模型型号。变更开关或型号须新建运行。

运行、续跑、报告重算和公开包校验都要求原始响应包含布尔值 `rerank_applied` 和空的 `degraded_reasons`。关闭重排或返回空证据时必须为 `false`。开启重排且返回多条证据时必须为 `true`。只返回一条时两种状态都合法，因为重排发生在 Top-K 裁剪之前。运行时拒绝的响应记为召回失败，续跑在连接服务前复核全部已保存的 MnemoTrace 召回，包括已有答案或评分的题目。

`backends.mnemotrace.rerank` 按每题最终通过验收的召回记录统计，包含尚未回答的题目。`applied` 和 `not_applied` 分别是已应用和未应用次数，`application_rate` 为已应用次数除以两者之和，分母为零时为 `null`。失败尝试不计入分母。重排费用不在现有计费范围内。

### 可选的来源原文

在 `[mnemotrace]` 中显式设置 `include_source_messages = true` 即可启用。需要调整时可按 [HTTP 召回选项](../docs/reference/http-api.md#召回选项) 配置 `source_top_k`。服务端控制原文返回规模，评测端仅按 token 预算组装上下文。仅使用服务返回且能映射到本次历史的原文。仅在全部事实装入后，才用剩余 `evidence_tokens` 按返回顺序追加完整消息，跳过放不下的消息。回答模型看到的原文只标注数据集提供的 `sent_at`，缺失时省略时间，尤其是 PersonaMem v2。系统接收时间仅保留在原始记录中。原文另受 `source_max_tokens`（默认 1536）限制，标识、角色、时间和分隔符计入预算。关闭时，显式填写 `source_top_k` 或 `source_max_tokens`都会在加载配置时触发警告，不影响运行。开启时，原文会发送给回答模型并保存在运行记录中，发布前须复核。

排名指标仅使用事实候选。上下文覆盖额外核验实际装入的原文。逐题答案记录 `used_source_ids`、`source_tokens` 和 `sources_truncated`。分组报告统计使用的消息总数 `source_messages_used`、使用和截断原文的题数 `questions_with_sources` 和 `sources_truncated_questions`，以及所有已回答题目（含零用量）的 `mean_source_tokens`。启用时，重算和校验需要同一 tokenizer，离线环境须预先准备缓存。

LongMemEval_S 含有单条消息打包后超过 64 KiB 的历史。示例设置 `max_body_bytes = 131072`。评测服务同步设置 `MNEMOTRACE_MAX_BODY_BYTES=131072`，使 API 接收评测端按 128 KiB 打包的请求。回答或裁判直连 DeepSeek 官方接口或阿里云百炼 DashScope 兼容接口时，可在对应模型段分别设置 `disable_thinking = "deepseek"` 或 `disable_thinking = "dashscope"`。 [配置模板](longmemeval.example.toml)

首次加载 DeepSeek tokenizer 时从 Hugging Face 下载固定修订的官方 `tokenizer.json`，缓存于 `.artifacts/eval-tokenizers/`，从缓存加载时也校验 SHA-256。本地窗口预检使用文本 token 数和固定的聊天封装余量，报告的模型调用用量取自模型 API。 [DeepSeek 官方 tokenizer](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash/blob/314113f8a7dadb388215396ba5fbee2c610a04d6/tokenizer.json)

五题并发试跑使用 5 个独立历史、`history_concurrency = 5` 和评测实例的 `MNEMOTRACE_WORKER_CONCURRENCY=5`。用同一份题单分别新建历史并发为 1 和 5 的运行，固定写入消费者、答评并发和模型配置。记录命令总耗时，并核对各阶段时延、429、超时、三组完成率和待清理空间数。补全并发首轮使用服务端默认值 4。 [写入消费者配置](../deploy/README.md#配置)

## 指标与结果解读

### 问答正确率

- **LongMemEval_S**。500 道题进入总体和分题型正确率，30 道弃答题另行报告。六类题型均有有效评分时，报告六类题型正确率的等权平均。
- **LoCoMo**。主正确率覆盖 1,540 道非对抗题，446 道对抗题单独报告。问答结果的指标名称使用“语义裁判正确率”。LoCoMo 原论文的问答结果使用 F1。 [LoCoMo 原论文](https://aclanthology.org/2024.acl-long.747/)
- **PersonaMem v2**。对同题同顺序的四个选项按回答字母计分。

LongMemEval_S 和 LoCoMo 的裁判响应须为 `yes` 或 `no`，允许大小写、外围空白和最多一个末尾英文句点。其余响应记录为评分失败，可续跑重评。

### 排名指标与上下文证据覆盖

| 基准 | 统计单位 | 计算规则 |
| --- | --- | --- |
| LongMemEval_S | 会话 | 470 道有证据题进入检索指标的适用范围。按候选顺序对会话 ID 去重，再计算前 K 个会话的任一命中、全部命中和 NDCG。 |
| LoCoMo | 原始发言 | 把组合证据 ID 拆成独立发言 ID。Recall@K 检查前 K 个候选覆盖的原始发言，NDCG@K 按含金标发言的候选位置计算。仍无法映射的标注写入 `unmapped_evidence`，对应题目仅参加问答评分。 |

排名指标仅在题目有完整的检索标注、召回结果有排名且来源可完整映射时计算。`results.jsonl` 使用 `retrieve.payload.is_ranked` 和 `retrieve.payload.sources_mappable` 分别记录排名与来源映射状态。空的排名召回在证据指标适用时计为零。来源无法完整映射时保留问答成绩，相应证据指标留空。`evidence_coverage.mapped` 记录可计算排名指标的题数，只有全部适用题都可计算时才汇总排名指标。

LongMemEval_S 和 LoCoMo 输出 `@5` 和 `@10`。启用 MnemoTrace 或 BM25 时，预检和发布校验要求 `top_k >= 10`。实际返回的候选短于截断点时，按对应基准的规则对已有排名计分。仅运行全文组或运行 PersonaMem v2 时，使用 `top_k` 的常规取值范围。

LongMemEval_S 另报 `context_evidence_coverage`，包括全文组。一个金标会话只要有一条带该来源的完整候选进入回答上下文，即计为覆盖。报告按实际装入的排名和原文统计，已移除部分候选计数 `partially_covered_questions`。所有适用题的上下文覆盖均可核验时，报告聚合覆盖率。 [上游检索脚本](https://github.com/xiaowu0162/LongMemEval/blob/9e0b455f4ef0e2ab8f2e582289761153549043fc/src/retrieval/run_retrieval.py#L269-L305)

### 时延、费用与失败

- 报告给出各阶段的样本数及 p50、p95 时延，单位为秒。`query_to_answer` 按同题召回和回答耗时之和计算。
- 回答和裁判费用按 `events.jsonl` 中已返回的 token 用量和配置价格估算，包含重跑及无效响应。用量不完整时，总费用留空，`measured_cost_usd` 记录可估算的部分。
- `historical_stage_failures` 按对照组和阶段累计失败，包含续跑前已记录的失败。

### 写入用量与费用

此步骤可选。使用普通 Worker 时照常评测问答和检索，写入费用为 `null`。需要计费时，在独立评测实例上沿用服务的数据库和模型环境配置，用下列入口启动所有消费写入队列的 Worker。不要让普通 Worker 同时领取这些任务。每个进程和每次重启使用新文件，已有文件不会被覆盖。

```sh
uv run --locked python -m eval.worker --usage-file .artifacts/eval-usage/worker-01.jsonl
```

可附加原 Worker 的并发和就绪探针参数。在另一终端执行 `run` 或 `resume`。等写入结束后正常停止评测 Worker，让它写入请求计数与采集错误数，再导入文件。多个文件重复传入 `--usage-file`。远程 Worker 的文件需先复制到运行评测命令的机器。

```sh
uv run --locked python -m eval import-usage --run-dir ".artifacts/eval/<run_id>" --usage-file .artifacts/eval-usage/worker-01.jsonl
```

命令离线更新 SQLite 和 `report.json`，输出新增请求数、重复数、未匹配数、新增请求中缺失用量的数量及不完整文件数。按本次已受理任务的 `operation_id` 关联写入，以 `attempt_id` 去重。重复导入不会重计，同一请求内容冲突或记录格式无效会回滚整批。续跑后导入新增文件，再运行 `report` 或 `export` 刷新快照。Worker 文件只包含计量字段和文件尾统计，核对导入结果后可清理，公开包从 `events.jsonl` 重算。

- [请求模式与计费角色](usage.py)决定每次请求需要哪些用量字段。抽取使用 `json_schema`、`json_object` 或 `prompt`，裁决使用 `noul`，嵌入使用 `embedding`。[费用汇总](results/write_usage.py)按角色匹配清单中的模型和价格。事件保留原始请求模式。
- `write_usage`、`decision_usage` 和 `embedding_usage` 分别汇总抽取、Jev Noul 裁决和嵌入请求。计入失败、纠错、传输重试以及重新写入产生的实际请求，排除召回、画像和摘要。裁决与嵌入只计输入。Noul 的 `usage.input_tokens` 记为 `prompt_tokens`。无待判配对时裁决可为零次。请求耗时有并发重叠，端到端写入时延仍取整段历史的 `ingest` 耗时。
- `write_coverage` 列出受理、成功、失败、未确认和已匹配任务数及缺失用量请求数。回执有事实变更却没有对应嵌入记录的任务计入 `missing_embedding_operations`，补齐文件后重算。仅保存原文的任务可以没有嵌入请求。
- `total_write_cost_usd` 为抽取、决策与嵌入三类费用之和。`write_cost_per_1000_messages_usd` 用总费用乘以 1000 再除以成功写入的消息数。幂等重放按任务去重，共享历史不按题目重复计数。分母为零时单位费用留空。
- 缺少必要用量、价格或任务关联，任务终态未确认，模型名与清单不符，或采集文件不完整时，总费用留空。`measured_write_cost_usd` 保留可估算部分。仅对已采集的请求和可观测的计费项估价，不能识别完全未提供的 Worker 文件中的全部漏记，也不代表服务商账单。费用缺失不影响问答评分。

## 产物与发布校验

| 文件 | 用途 |
| --- | --- |
| `manifest.json` | 脱敏运行清单，记录协议版本、数据修订与校验和、配置声明的模型和服务版本、选题及源码指纹。 |
| `questions.jsonl` | 冻结的逐题输入和评分标注。 |
| `results.jsonl` | 按对照组和题目 ID 排序，每行包含该题已提交的召回、回答、评分与各阶段耗时。MnemoTrace 召回包含实际使用的 `space_id`。评分保留判定和适用的裁判响应，裁判提示可用冻结题单、实际回答和版本化模板重建。 |
| `events.jsonl` | 写入、失败、清理和模型调用事件，包含重跑过程中的已返回响应与用量。 |
| `report.json` | 各组的汇总指标、模型实际返回名称、运行完整性、空间状态和发布校验结果。 |
| `run.sqlite3` | 本地续跑与清理的原始记录，包含实际端点和凭据变量名，供维护者保留。 |

正式运行应从可核验的 Git 提交启动。运行清单在创建时记录评测源码的指纹和匹配的提交，发布校验据此复核评测代码、协议文件与依赖输入。

评测命令使用协议 `mnemotrace-eval-1`。仅接受当前结构的运行和公开包。所有清单必须包含带时区的 `started_at`，包括仅运行基线的清单。缺少该字段的同名历史清单和其他协议版本须使用原版本代码处理，不推断历史重排设置。

`run`、`resume` 和 `cleanup` 更新 SQLite 和 `report.json`。`validate --run-dir` 从 SQLite 重算并输出报告。`report` 刷新报告并导出当前逐题快照，部分运行只导出已提交的阶段。续跑或清理后，如需最新的逐题文件，再执行一次 `report`。将下面的 `<run_id>` 替换为运行输出的 ID。

```sh
uv run --locked python -m eval validate --run-dir ".artifacts/eval/<run_id>"
uv run --locked python -m eval report --run-dir ".artifacts/eval/<run_id>"
```

| 状态字段 | 含义 |
| --- | --- |
| `complete` | 当前清单内的阶段记录齐全，评分和响应模型检查通过，剩余空间均为主动保留。 |
| `source_verified` | 记录的 Git 提交能还原与运行清单一致的源码指纹。 |
| `publishable` | 运行满足导出门槛。运行完整，同次三组覆盖该基准的全量题目，本次空间均已清理，且源码指纹可核验。 |

### 导出与校验公开包

`export` 从符合门槛的运行生成一份独立快照，写完所有文件后提交到运行目录下的新子目录，并输出 `bundle_dir`。把该路径填入第二条命令，也可以把整个公开包复制到其他位置校验。

```sh
uv run --locked python -m eval export --run-dir ".artifacts/eval/<run_id>"
uv run --locked python -m eval validate --for-publication "<bundle_dir>"
```

公开包包含脱敏的 `manifest.json`、三份 JSONL、`report.json`，以及 `bundle.json`。公开包沿用 `manifest.json` 的评测协议版本。`bundle.json` 记录运行 ID、登记空间数量、各文件的 SHA-256 和记录数。校验只读公开包及本地 Git 提交，顺序读取逐题记录，同时核对校验和、题目顺序、阶段覆盖与已保存判定，并重算包内报告。接收者须在含有所记录 Git 提交的仓库环境中运行校验。每次导出生成新的公开目录，续跑后可导出新的快照。

发布前，按数据许可和仓库规则人工复核公开包中的原始模型响应和证据文本。公开包的校验和用于检查归档内容的一致性。 [发布包实现](results/bundle.py) · [仓库评测规则](../AGENTS.md#验证与评测)

## 续跑与空间清理

`resume` 先核对配置、源码指纹、锁定数据和题目清单，并重新预检输入预算，再补跑缺失阶段。指定 `--from-stage answer` 可重跑回答和评分，指定 `--from-stage score` 可使用已保存的回答重新评分。已有召回结果可直接用于回答和评分。

即使评测协议和字段相同，修改评测源码也会改变指纹。续跑旧任务时请使用该运行对应的源码和依赖版本。公开包可通过 `validate` 离线复算。

按 Ctrl+C 后停止派发历史和答评任务。正在写入的历史在会话或批次边界停止，已受理的批次继续轮询至结束或超时。已启动的答评完成或超时后，评测回收待清理空间并更新报告。续跑时，已落盘但未评分的题与缺失历史并行调度，已保存的答案用于补评分。

`run` 默认保留已完整写入的空间，写入未完成的空间会自动回收。可在 `report.json` 的 `retained_spaces` 中找到对应空间的 ID。该列表的 `question_ids` 只列出已在对应空间成功召回并保存结果的题目，可能为空。需要自动回收本次运行创建的空间时，用 `run --no-keep-spaces`。若运行时已保留空间，正式导出前须执行 `cleanup`。

```sh
uv run --locked python -m eval resume --run-dir ".artifacts/eval/<run_id>"
uv run --locked python -m eval cleanup --run-dir ".artifacts/eval/<run_id>"
```

- **账号核对。** 清理或续跑需要访问远端空间时，先通过 `GET /v1/me` 核对运行开始时登记的账号。同一账号轮换密钥后可以继续。账号无法确认时保留运行记录与空间登记。
- **补跑召回。** 召回齐全的历史可直接补跑答评。如果缺召回的历史仍有保留空间，先运行 `cleanup`，然后续跑。旧空间确认清理后，续跑为该历史新建空间并重写原始历史。同一历史的全部 MnemoTrace 题目重新召回、答评，之前的调用和用量仍记入运行事件。
- **清理重试。** `cleanup` 优先按登记的空间 ID 删除。创建结果未知且缺少 ID 时，按评测生成的名称分页查找。唯一匹配先登记 ID，再删除。查找失败、存在多个匹配或删除结果未确认时保留登记。确认原创建请求已结束而仍无匹配时，可使用 `cleanup --confirm-settled` 解除待确认的登记。
- **报告刷新。** 清理开始时报告标记清理结果待确认，结束后更新 `retained_spaces` 和 `pending_cleanup_count`。清理中断后，可重跑 `cleanup`，或用 `report` 从 SQLite 刷新报告状态。

## 代码导航

- 命令解析、预检、执行和续跑入口。 [命令入口](__main__.py) · [运行流程](runner.py)
- 静态注册表指向各基准定义。新增基准时，基准类型、注册表和数据锁使用同一名称。每个基准声明数据加载、判分、排名截断、适用的 BM25 切块和报告指标。基准扩展字段须与所在报告的核心字段名称互异。 [基准注册表](benchmarks/registry.py) · [基准定义](benchmarks/definition.py)
- 全文与 BM25 的原文候选、MnemoTrace 的 HTTP 请求和统一的回答输入。 [本地对照组](backends.py) · [MnemoTrace HTTP 适配器](mnemotrace.py) · [HTTP 限制与标识格式](mnemotrace_contract.py) · [回答模块](reader.py)
- 远端空间的登记、保留与清理。确认清理后，SQLite 在同一事务中撤销登记并保存清理事件。 [评测空间生命周期](spaces.py) · [本地记录](results/artifacts.py)
- 逐题记录、源码指纹和报告重算。 [结果模块](results/) · [离线评测测试](../tests/eval/)
