# HTTP API v1 接入指南

MnemoTrace 以空间组织跨会话记忆。应用把消息写入某个会话，等待后台任务完成，再从同一空间召回事实和原文证据。

本文先给出可运行的写入与召回流程，再按资源列出端点、响应字段和通用约定。部署和密钥签发见[快速开始](../../README.zh-CN.md#快速开始)，TypeScript 示例见 [SDK 指南](../../clients/typescript/README.md)。

## 地址、认证与契约

- 本地默认地址为 `http://127.0.0.1:8000`。业务接口使用 `/v1`，`GET /livez`、`GET /readyz` 和 `GET /openapi.json` 可用于检查服务。 [部署验收](../../deploy/README.md#部署验收)
- SDK 和命令行的业务请求带上 `Authorization: Bearer <API 密钥>`。服务端从凭据识别账号并校验空间归属。
- `GET /v1/me` 返回当前账号的 `owner_id` 和 `default_space_id`，响应带有 `Cache-Control: no-store`。同一账号的所有密钥共用默认空间。
- `PATCH /v1/me` 接受 `{"default_space_id":"<当前账号的空间 ID>"}` 并返回更新后的账号。空间不存在或不可访问时返回 `404 space_not_found`。
- 路径中的空间、任务、事实和消息 ID 由 API 返回，格式为 32 位小写十六进制。
- 带 JSON 正文的接口使用 `Content-Type: application/json`；创建会话、删除资源、清空空间和请求画像刷新时发送空正文。
- 时间使用带时区的 RFC 3339，最多六位小数。列表响应返回 `items` 和 `next_cursor`。

### 浏览器控制台会话

- `POST /v1/console/session` 使用 Bearer 密钥登录并设置会话 Cookie，`GET` 使用 Cookie 恢复会话。两者成功时返回 `200`、账号信息和公开的 `console_session_id`。无效密钥或会话返回 `401`。
- 控制台的业务请求和 `DELETE /v1/console/session` 使用 Cookie，并在 `X-MnemoTrace-Console-Session` 请求头发送当前公开会话 ID。会话已切换时返回 `409 console_session_changed`，页面重新查询会话。退出成功和重复退出均返回 `204`。
- 登录和退出使用空正文。登录、退出和通过 Cookie 鉴权的写请求要求 `Origin` 与部署配置的控制台地址一致。显式发送 Bearer 凭据的业务请求继续按 Bearer 方式认证。 [控制台部署配置](../../deploy/README.md#控制台登录)

### 请求限制与默认值


| 项                   | 限制                                                 |
| ---------------------- | ------------------------------------------------------ |
| 空间名称             | 1–128 字符，去首尾空白                              |
| 会话消息批次         | 1–64 条；`role` 为 `user` 或 `assistant`            |
| `Idempotency-Key`    | 1–128 个可见 ASCII 字符                             |
| 列表 `limit`         | 1–100，默认 50                                      |
| `top_k`              | 1–100，默认 15                                      |
| `query`              | ≤4096 字符                                          |
| 请求体               | 默认最多 64 KiB，由 `MNEMOTRACE_MAX_BODY_BYTES` 配置 |
| ID 与时间            | 会话 ID 见[提交写入](#提交写入)，其他 ID 为 32 位小写十六进制；时间为带时区的 RFC 3339     |

## 写入并召回一条记忆

准备 Bash、`curl` 和 Python 3（命令为 `python3`）。把已签发的 `token` 设为 `MNEMOTRACE_API_KEY`；如果服务地址不同，设置 `MNEMOTRACE_BASE_URL`。以下步骤在同一个 Bash 会话中运行。

### 配置请求

```bash
: "${MNEMOTRACE_API_KEY:?请先设置 MNEMOTRACE_API_KEY}"
BASE_URL="${MNEMOTRACE_BASE_URL:-http://127.0.0.1:8000}"
BASE_URL="${BASE_URL%/}"

api() {
  curl -fsS -H "Authorization: Bearer $MNEMOTRACE_API_KEY" "$@"
}

api_field() {
  local field="$1" response
  shift
  response=$(api "$@") || return
  python3 -X utf8 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$field" <<< "$response"
}
```

### 选择空间

将 `SPACE_ID` 设为 `admin issue` 或 `GET /v1/me` 返回的 `default_space_id`，也可使用当前账号的其他空间 ID。确认请求成功后，可直接提交写入。

```bash
SPACE_ID='替换为已有空间 ID'
api "$BASE_URL/v1/spaces/$SPACE_ID"
```

空间响应包含 `space_id`、名称、记忆策略和创建时间：

```json
{
  "space_id": "…",
  "name": "default",
  "memory_decay": false,
  "profile_auto_refresh": false,
  "session_summary_enabled": false,
  "created_at": "2026-11-26T09:00:00Z"
}
```

### 创建空间

可指定 IANA 时区 `timezone`，例如 `Asia/Shanghai`。省略时使用[部署默认值](../../deploy/README.md#配置)。创建、列表和详情响应返回已保存的时区，创建后不可更改。

运行独立演示时，创建一个专用空间。成功返回 `201 Created`，`Location` 指向新空间；`name` 为 1–128 字符。

```bash
SPACE_ID=$(api_field space_id -X POST "$BASE_URL/v1/spaces" \
  -H 'Content-Type: application/json' \
  -d '{"name":"http-v1-demo"}')
```

### 创建会话

只在需要提前获取服务端 ID 时调用。

```bash
SESSION_ID=$(api_field session_id -X POST "$BASE_URL/v1/spaces/$SPACE_ID/sessions")
```

创建会话时发送空正文，成功返回 `201 Created`，`Location` 指向该会话；响应包含 `session_id` 和 `created_at`。

### 提交写入

HTTP 与 MCP 的 `remember` 共用会话和幂等规则。可选的 `session_id` 区分大小写，允许 1 至 128 位英文字母、数字、下划线和连字符。ID 会出现在资源 URL 中，请勿包含个人信息或凭据。

- 省略或传 `null` 时，每个新批次创建独立会话，服务端生成 32 位小写十六进制 ID。
- 提供 `"session_id":"chat-1"` 时，在当前空间首次创建、后续追加。其他空间独立处理同名会话。
- 同一空间内重试必须保持原幂等键和请求内容，首次省略 ID 时重试也要省略。HTTP 的 `Idempotency-Key` 对应 MCP 的 `idempotency_key`。跨入口重放返回同一任务，换会话或消息会返回 `idempotency_conflict`。
- 擦除会话或清空空间后，原会话 ID 和原写入键均不可复用。读取或删除不存在的会话不会创建会话。

每次提交一个按原始发言顺序排列的消息批次。`messages` 包含 1 到 64 条消息，`role` 可为 `user` 或 `assistant`。已知发言时刻时，可传入带时区的 RFC 3339 `sent_at`。对新任务，发言时刻须能转换到空间创建时固定的时区，否则返回 `422 invalid_request` 并指向对应的 `sent_at` 字段。省略时使用任务接收时刻。在已有空间接入时，把示例消息换成实际消息。 [空间默认时区配置](../../deploy/README.md#配置)

```bash
WRITE_KEY=$(python3 -c 'from uuid import uuid4; print(uuid4().hex)')
WRITE_BODY='{"messages":[{"role":"user","content":"我工作日坐地铁上班。"}]}'

OPERATION_ID=$(api_field operation_id -X POST "$BASE_URL/v1/spaces/$SPACE_ID/remember" \
  -H 'Content-Type: application/json' \
  -H "Idempotency-Key: $WRITE_KEY" \
  -d "$WRITE_BODY")
```

`202 Accepted` 表示服务已持久接收任务，`Location` 指向任务详情。响应包含任务 ID、最终会话 ID、状态和领取次数：

```json
{
  "operation_id": "…",
  "session_id": "…",
  "status": "queued",
  "attempts": 0,
  "created_at": "2026-11-26T09:00:00Z",
  "updated_at": "2026-11-26T09:00:00Z"
}
```

`Idempotency-Key` 按空间生效。客户端应为每批逻辑写入保留原键、空间 ID、会话 ID 和消息；重试时不要生成新键。

### 等待任务完成

```bash
api "$BASE_URL/v1/spaces/$SPACE_ID/operations/$OPERATION_ID"
```

收到 `queued` 或 `running` 时，在客户端的等待预算内继续查询同一任务；有 `next_retry_at` 时等到该时刻再查。收到 `succeeded` 后继续召回。遇到超时或失败时，按下文处理。 [幂等重试与恢复](#幂等重试与恢复)


| `status`    | 含义                                                                              |
| ------------- | ----------------------------------------------------------------------------------- |
| `queued`    | 等待处理或后台重试。                                                              |
| `running`   | 本次尝试已被 worker 领取。worker 中断时，任务可能保持此状态直到租约到期。         |
| `succeeded` | 原文已提交，响应包含 `message_ids` 和 `fact_change_count`。事实变更数可以为 `0`。 |
| `failed`    | 任务已结束。从 `error.code` 和可用的 `error.stage` 定位失败。                     |

任务成功时，详情响应类似：

```json
{
  "operation_id": "…",
  "session_id": "…",
  "status": "succeeded",
  "attempts": 1,
  "created_at": "2026-11-26T09:00:00Z",
  "updated_at": "2026-11-26T09:00:02Z",
  "message_ids": ["…"],
  "fact_change_count": 1
}
```

`attempts` 是 worker 已成功领取任务的次数。新任务从 `0` 开始，首次领取、后台重试和租约到期后的接管均计入，最多为 `3`。提交回执、任务详情和任务列表都返回此字段。`error.stage` 的取值为 `extraction`、`embedding`、`adjudication` 或 `publish`。

`error.code` 为 `extraction_input_too_large` 时，本批原文未提交。请把消息拆成更小且语义完整的批次，为每个新批次使用新的幂等键。 [模型上下文配置](model-configuration.md#选择补全的-json-输出模式)

### 召回并查看原文

在同一空间发起召回。接入已有空间时，将示例问题换成与实际消息相关的问题。证据正文在 `evidence[].text`，原文 ID 在 `evidence[].source_message_ids`。以下命令打印召回结果，并读取第一条带来源的证据所引用的首条原文。

```bash
RECALL_RESPONSE=$(api -X POST "$BASE_URL/v1/spaces/$SPACE_ID/recall" \
  -H 'Content-Type: application/json' \
  -d '{"query":"我工作日怎么上班？","top_k":3}') && {
  printf '%s\n' "$RECALL_RESPONSE"

  MESSAGE_ID=$(python3 -X utf8 -c '
import json, sys
evidence = json.load(sys.stdin)["evidence"]
print(next((item["source_message_ids"][0] for item in evidence if item["source_message_ids"]), ""))
' <<< "$RECALL_RESPONSE")

  if [[ -n "$MESSAGE_ID" ]]; then
    api "$BASE_URL/v1/spaces/$SPACE_ID/messages/$MESSAGE_ID"
  fi
}
```

一次成功的召回响应包含证据、有效期和来源：

```json
{
  "evidence": [
    {
      "fact_id": "…",
      "text": "工作日坐地铁上班。",
      "kind": "STATE",
      "schedule": null,
      "valid_at": {"value": "2026-10-01T00:00:00Z", "precision": "DAY"},
      "invalid_at": null,
      "source_message_ids": ["…"],
      "relation": null
    }
  ],
  "degraded_reasons": [],
  "rerank_applied": false,
  "truncated": false,
  "source_messages": null,
  "source_messages_truncated": false
}
```

`GET /v1/spaces/{space_id}/messages/{message_id}` 返回 `message_id`、`session_id`、`role`、`content`、`sent_at` 和 `created_at`。若 `evidence` 为空，检查 `fact_change_count`、召回条件和响应中的 `degraded_reasons`。演示结束后，可按[数据生命周期指南](../guides/data-lifecycle.md#选择操作)删除本次创建的专用空间。

## 端点索引

所有业务端点位于 `/v1`。创建空间和会话返回 `201` 和 `Location`；`remember` 和画像刷新返回 `202` 和 `Location`；列表端点返回 `items` 和 `next_cursor`；删除或清空返回 `204`。


| 资源 | 方法与路径                                                         | 用途                           |
| ------ | -------------------------------------------------------------------- | -------------------------------- |
| 账号 | `GET /v1/me`                                                      | 读取账号与默认空间             |
| 账号 | `PATCH /v1/me`                                                    | 设置默认空间                   |
| 空间 | `POST /v1/spaces`                                                  | 创建空间                       |
| 空间 | `GET /v1/spaces`                                                   | 列出空间                       |
| 空间 | `GET /v1/spaces/{space_id}`                                        | 读取空间                       |
| 空间 | `GET /v1/spaces/{space_id}/stats`                                  | 读取空间总览统计               |
| 空间 | `PATCH /v1/spaces/{space_id}`                                      | 更新名称、记忆策略或 MCP 设置  |
| 空间 | `POST /v1/spaces/{space_id}/purge`                                 | 清空空间；需 `Idempotency-Key` |
| 空间 | `DELETE /v1/spaces/{space_id}`                                     | 删除空间，保留至少一个空间     |
| 会话 | `POST /v1/spaces/{space_id}/sessions`                              | 创建会话；空正文               |
| 会话 | `GET /v1/spaces/{space_id}/sessions`                               | 列出会话                       |
| 会话 | `GET /v1/spaces/{space_id}/sessions/{session_id}`                  | 读取会话                       |
| 会话 | `DELETE /v1/spaces/{space_id}/sessions/{session_id}`               | 擦除会话                       |
| 会话 | `GET /v1/spaces/{space_id}/sessions/{session_id}/messages`         | 列出会话原文                   |
| 写入 | `POST /v1/spaces/{space_id}/remember`                              | 提交消息批次                   |
| 写入 | `GET /v1/spaces/{space_id}/operations`                             | 列出任务                       |
| 写入 | `GET /v1/spaces/{space_id}/operations/{operation_id}`              | 读取任务                       |
| 写入 | `GET /v1/spaces/{space_id}/operations/{operation_id}/fact-changes` | 列出任务的事实变更             |
| 召回 | `POST /v1/spaces/{space_id}/recall`                                | 召回证据                       |
| 问答 | `POST /v1/spaces/{space_id}/answer`                                | 流式返回证据和回答             |
| 事实 | `GET /v1/spaces/{space_id}/facts`                                  | 列出事实                       |
| 时间线月份 | `GET /v1/spaces/{space_id}/timeline/months` | 按空间时区列出有可见主事实的月份 |
| 时间线 | `GET /v1/spaces/{space_id}/timeline`                             | 按发生时间列出时间线与替换链   |
| 事实 | `GET /v1/spaces/{space_id}/facts/{fact_id}`                        | 读取事实                       |
| 事实 | `GET /v1/spaces/{space_id}/facts/{fact_id}/changes`                | 列出事实变更                   |
| 事实 | `DELETE /v1/spaces/{space_id}/facts/{fact_id}`                     | 删除事实                       |
| 原文 | `GET /v1/spaces/{space_id}/messages/{message_id}`                  | 读取原文                       |
| 关系 | `GET /v1/spaces/{space_id}/graph`                                  | 浏览空间内的实体关系 |
| 画像 | `GET /v1/spaces/{space_id}/profile`                                | 读取画像                       |
| 画像 | `POST /v1/spaces/{space_id}/profile/refresh`                       | 请求刷新；202 和 `Location`    |
| 健康 | `GET /livez`                                                       | 存活检查                       |
| 健康 | `GET /readyz`                                                      | 就绪检查                       |
| 契约 | `GET /openapi.json`                                                | OpenAPI 文档                   |

删除事实、擦除会话、清空空间或删除空间时，按[数据生命周期指南](../guides/data-lifecycle.md#选择操作)选择接口、判断重试方式并核对结果。

## 空间配置与派生数据

### 空间总览统计

`GET /v1/spaces/{space_id}/stats` 从同一数据库快照读取空间统计。空空间的四项总数为 `0`，按日和按标签统计均返回 `{}`。

| 字段 | 统计范围 |
| --- | --- |
| `current_fact_count` | 请求时点有效的事实，沿用事实列表的 `state=current`。 |
| `historical_fact_count` | 截至请求时点已结束有效期的事实，沿用 `state=history`。 |
| `session_count` | 已登记的会话，包括尚无原文的会话。 |
| `message_count` | 已保存的会话原文条数。 |
| `daily_fact_counts` | 按写入时间 `created_at` 的空间当地自然日统计事实数量，键为 `YYYY-MM-DD`，省略没有记录的日期。 |
| `label_counts` | 按标签名统计事实数量。多标签事实分别计入每个标签，计数之和可能超过事实总数。 |

事实计数沿用事实列表的默认可见范围，排除敏感事实。按日和按标签统计使用 `state=all`，包含尚未生效的事实。删除事实后，相应计数随之减少。空间不存在或不可访问时返回 `404 space_not_found`。

### 空间配置

`PATCH /v1/spaces/{space_id}` 更新空间名称、记忆策略或 MCP 设置。正文至少包含一个字段，省略的字段保留原值。


| 字段                      | 类型                | 说明                   |
| --------------------------- | --------------------- | ------------------------ |
| `name`                    | string，1–128 字符 | 空间名称               |
| `memory_decay`            | boolean             | 启用显著度衰减         |
| `profile_auto_refresh`    | boolean             | 事实变更后自动刷新画像 |
| `session_summary_enabled` | boolean             | 追加原文后滚动摘要     |
| `mcp_enabled_tools` | string 数组或 `null` | `null` 继承部署级白名单，`[]` 禁用该空间的全部 MCP 工具。非空数组填写不重复的[工具名](mcp.md#工具与恢复)。 |
| `mcp_instructions` | string 或 `null` | 提供给 MCP 客户端的空间说明，最多 4,000 字符，须含非空白字符。`null` 清除说明。 |

```json
{
  "profile_auto_refresh": true,
  "session_summary_enabled": true
}
```

成功时返回更新后的空间。创建、读取、列出和更新空间时返回的空间对象均包含 `mcp_enabled_tools` 和 `mcp_instructions`，新建空间的两个字段默认为 `null`。画像刷新和会话摘要的自动机制按空间开启，默认关闭，行为细节见[记忆引擎架构](../architecture/memory.md#后台派生数据)。

### 用户画像

`GET /v1/spaces/{space_id}/profile` 返回当前可见画像和刷新状态：


| 字段                                | 含义                                                 |
| ------------------------------------- | ------------------------------------------------------ |
| `profile.basic`                     | 身份与基础信息                                       |
| `profile.communication_preferences` | 沟通偏好                                             |
| `profile.preferences`               | 一般偏好                                             |
| `profile.constraints`               | 约束与禁止事项                                       |
| `updated_at`                        | 当前画像内容的写入时间                                 |
| `refresh_status`                    | `idle`、`queued`、`running`、`succeeded` 或 `failed` |
| `next_retry_at`                     | 下次可重试时间                                       |
| `refresh_error.code`                | 最近一次刷新的公开错误分类                           |

每个画像条目包含 `text` 和支撑它的 `fact_ids`。同一事实可以为多个分组提供证据。一次刷新统一发布整份画像。等待刷新或刷新失败时，接口继续返回上一版中证据仍有效的条目。`profile_input_too_large` 表示任一待刷新组的有效证据超过条数上限，或合并后的请求超过模型上下文预算。

`POST /v1/spaces/{space_id}/profile/refresh` 发送空正文，请求重算四组，返回 `202` 和 `Location`。之后轮询 `GET /profile` 查看整次刷新状态。

## 幂等重试与恢复

`remember` 的 `Idempotency-Key` 使用 1 到 128 个可见 ASCII 字符，按空间生效。客户端应为每批逻辑写入保留原键、空间 ID、会话 ID 和消息。同一空间用相同键重放原会话与原消息，会返回原任务及其当前状态和领取次数。用同一键换会话或消息，则返回 `409 idempotency_conflict`。

- **提交结果不明**。连接中断、提交超时或收到 `503 commit_outcome_unknown` 时，用原请求和原幂等键重试。
- **已经取得任务 ID**。连接恢复或客户端等待超时后，继续查询同一任务。有 `next_retry_at` 时等到该时刻再查。停止轮询后，后台仍可处理任务。
- **worker 中断**。保持轮询同一任务。租约到期后，有剩余尝试次数的任务由可用的 worker 自动接管，任务 ID 保持不变。 [worker 恢复](../../deploy/README.md#恢复后台写入)
- **任务最终失败**。先处理失败原因。如果仍需写入且原空间和会话可用，使用客户端保留的输入和新幂等键提交。新任务进入该会话的队尾，旧键仍返回原失败任务。失败任务结束时，服务清除其待处理消息。

## 召回选项

`recall` 的请求字段：


| 字段                 | 类型与默认值         | 用法                                                                                                             |
| ---------------------- | ---------------------- | ------------------------------------------------------------------------------------------------------------------ |
| `query`              | string，≤4096 字符  | 必填。用于生成查询向量和词法检索。                                                                               |
| `top_k`              | int，1–100，默认 15 | 限制返回的证据条数。                                                                                             |
| `reference_time`     | RFC 3339，可选       | 指定本次查询的参考时刻（省略时使用服务端当前时间）。召回沿完整时间线检索，不按时间硬过滤历史或未来事实；显式传入时跳过显著度读取与使用写回。 |
| `filters`            | object，可选         | `labels` 为标签数组，任一匹配即可；`source` 为 `extracted` 或 `manual`。                                         |
| `graph`              | object，可选         | `origin_entity_ids` 最多 32 个；`predicates` 为 1–32 个谓词；`max_hops` 为 1–4，默认 2。省略起点时由服务选择。 |
| `rerank`             | bool，可选           | 省略时使用已配置的重排器；`false` 跳过，`true` 要求服务端已配置重排器。                                          |
| `prefer_recent`      | bool，默认 `false`   | 以 `reference_time` 为准，近期生效最多加分 5%，30 天减半。未知和未来起点不加分。                                                                 |
| `track_usage`        | bool，默认 `true`    | 对启用了显著度衰减的空间，可设为 `false` 关闭此次召回的使用记录。                                                |
| `include_sensitive`  | bool，默认 `false`   | 设为 `true` 可纳入带敏感标记的事实。                                                                             |
| `include_source_messages` | bool，默认 `false` | 显式请求关联原文，问答时也会发送给回答模型。 |
| `source_top_k` | int，1–100，默认 3 | 仅当 `include_source_messages=true` 时可传入，否则返回 `422 invalid_request`。取最终返回的前 K 条事实的来源，实际不足 K 条时使用全部返回事实，最多读取 128 个不同消息 ID。 |

**正文预算**

| 入口 | 事实正文 | 原文正文 |
|---|---|---|
| HTTP `/recall` | 仅限制条数，不限制总字符数 | 8000 字符 |
| HTTP `/answer`、MCP `recall` | 12000 字符 | 8000 字符 |

服务端在排序和 `top_k` 裁剪后按 Unicode 码点计量正文。事实与原文分别计量，调用方无法调整字符上限。事实超限时保留能完整放入的排序前缀，`truncated` 为 `true`。原文只取自最终返回的事实。

开启后，`source_messages` 按事实排名和引用顺序返回去重的完整消息，字段与单条原文接口一致。放不下的消息跳过，后续较短消息仍可返回。超出数量或字符上限、来源已缺失时 `source_messages_truncated` 为真。关闭时分别为 `null` 和 `false`，开启但无可用原文时返回空数组。

在线问答向模型提供原文时，按空间时区标注发言时间 `sent_at`。缺少发言时间时，将系统收录时间标为 `received_at`，并提示模型不能依据它推断原文中相对日期的含义。该标签只用于模型输入，HTTP 原文仍返回 `sent_at` 和 `created_at`。

**原文可见性**　原文按当前账号和空间权限读取。`include_sensitive` 只筛选事实，整条消息可能还包含已过期的信息或敏感内容。仅在允许接收原文时开启，调用问答前还应确认允许向配置的回答模型发送原文。

HTTP（含 SSE）统一用 UTC 整秒表示业务时间，系统时间保留亚秒精度。事实、召回证据和审计中的业务时间与日程子字段使用 `{"value":"2026-10-01T00:00:00Z","precision":"MONTH"}` 或 `null`。精度为 YEAR、MONTH、WEEK、DAY、HOUR、MINUTE 或 SECOND。按空间时区解释单位起点，展示时保留精度。业务截止与执行结束均不含终点。

召回证据字段


| 字段                 | 含义                         |
| ---------------------- | ------------------------------ |
| `fact_id`            | 事实 ID                      |
| `text`               | 事实正文                     |
| `kind` | `STATE` 持续状态、`EVENT` 事件或 `PLAN` 计划 |
| `schedule` | 计划的执行起点、排他终点和期限（`start`、`end`、`deadline`），无日程时为空 |
| `valid_at`           | 业务有效起点，未知时为空     |
| `invalid_at`         | 业务有效截止，尚无截止时为空 |
| `source_message_ids` | 事实引用的原文 ID，去重并按首次加入顺序排列，可来自同一空间内的不同会话 |
| `relation`           | 实体关系端点；普通事实为空   |

`rerank_applied` 表示本次是否实际重排。成功响应必须包含 `degraded_reasons` 数组，正常为 `[]`。向量化超时（`embedding_timeout`）会跳过向量和重排，重排超时（`reranker_timeout`）会沿用预算内的融合分数。两者互斥。日期解析故障（`date_parser_unavailable`）可独立出现或排在以上原因之后，仍保留可识别的时间方向。任何降级都跳过访问强化。问答的 evidence 事件和 MCP 召回沿用相同字段。空的 `evidence` 表示此次请求未返回证据。

## 流式问答

`POST /v1/spaces/{space_id}/answer` 接收[召回选项](#召回选项)中的 JSON 字段。

成功响应为 `200 text/event-stream`，事件按以下顺序发送。

| 事件 | 次数 | `data` 中的 JSON |
| --- | --- | --- |
| `evidence` | 一次 | 与 `recall` 相同的证据响应。 |
| `delta` | 零次或多次 | `{"text":"回答增量"}`，按到达顺序拼接。 |
| `done` | 一次 | 对象的 `answer_status` 为 `answered`、`no_evidence`、`model_not_configured`、`model_failed` 或 `empty`。 |

每帧以空行结束。收到完整的 `done` 后按其状态处理回答。流提前关闭时，已收到的文字属于部分输出。模型在流开始后失败时会发送 `model_failed`，先前发出的证据仍可用。流开始前的失败使用 [HTTP 错误响应](#错误响应)。

## 列表、分页和审计

列表接口返回 `items` 和 `next_cursor`。首页可传 `limit`（1–100，默认 50）。获取下一页时保留原查询的资源范围和筛选条件，把响应中的 `next_cursor` 原样作为 `cursor` 传入；`next_cursor` 为 `null` 时已到末页。

`GET /v1/spaces/{space_id}/graph` 读取实体间的关系事实，无需配置模型。它与召回中的 `graph` 参数独立。支持下列查询参数。

| 参数 | 语义 |
|---|---|
| `q` | 可省略。去除首尾空白后为 1–256 个字符，按两端实体名称或谓词匹配不区分大小写的字面子串。 |
| `state` | 与事实列表相同，默认 `current`。可选 `history` 或 `all`。 |
| `include_sensitive` | 默认为 `false`，仅在显式开启时包含敏感事实。 |
| `entity_types` | 可重复，取值为 `User`、`Entity`、`Location`、`Organization`。任一端点命中任一指定类型即返回整条关系及两端。`Entity` 仅匹配通用实体。 |
| `limit` | 1–500，默认 500，按关系条数限制。 |

先筛选再按 `created_at`、`fact_id` 降序截断。`has_more` 为真时可缩小搜索范围。结果不提供分页游标。`nodes` 按 `entity_id` 去重，提供 `name`、`entity_type` 和 UTC 创建时间 `created_at`。省略 `q` 和 `entity_types` 时始终包含固定用户，独立用户节点不占关系额度。指定其中任一参数时只返回匹配关系涉及的节点，无匹配时两个数组均为空。

例如 `?entity_types=Location&entity_types=Organization` 查询涉及地点或组织的关系。节点类型为当前分类，隐藏敏感关系或擦除分类来源后仍可能显示该分类。详见[实体分类](../architecture/memory.md#实体分类)。

`edges` 每条对应一条 `fact_id`，包含 `subject_entity_id`、`predicate`、`object_entity_id`、`text`、`kind`、`schedule`、`valid_at`、`invalid_at`。服务以响应中的 `evaluated_at` 判断 `status`，起点包含、截止不包含。尚未生效为 `future`，已截止为 `history`，其余为 `current`。

`GET /v1/spaces/{space_id}/facts` 支持以下筛选参数。使用游标续页时保留原搜索词和其他筛选条件。


| 参数                | 用法                                                                                                       |
| --------------------- | ------------------------------------------------------------------------------------------------------------ |
| `state`             | `current`（默认，当前有效）、`history`（在参考时点已截止）或 `all`（完整时间线）；`all` 时不能传 `as_of`。 |
| `as_of`             | 按业务有效时间筛选；省略时使用当前时点。                                                                   |
| `include_sensitive` | 默认 `false`；设为 `true` 纳入敏感事实。                                                                   |
| `labels`、`source`  | 按标签和创建来源筛选。                                                                                     |
| `q`                 | 按正文匹配字面子串，大小写不敏感。去除首尾空白后须为 1–256 个字符。`%`、`_` 和反斜杠按原字符匹配。 |

`GET /v1/spaces/{space_id}/operations` 支持按 `status`（`queued`、`running`、`succeeded`、`failed`）和 `session_id` 筛选。

`GET /v1/spaces/{space_id}/timeline` 的主轴只包含有明确发生时间（`valid_at`）且没有可见当前截止归因的事实，按 `valid_at` 倒序稳定分页。每条记录的 `superseded` 包含沿当前截止归因追溯的全部可见旧事实。`include_sensitive` 默认为 `false`，此时替换链在敏感节点处断开，有发生时间的可见旧事实可回到主轴。

`/timeline` 和 `/timeline/months` 均接受 `calendar_only`（默认 `false`）。传 `true` 时在分页与月份聚合前仅保留日、小时、分钟或秒精度的主事实，替换链仍可含年、月、周精度。计划按成立时间 `valid_at` 定位，执行区间与期限只作补充。服务端按空间时区聚合月份，控制台按同一时区换算月界。

可选的 RFC 3339 参数 `since`（含）和 `before`（不含）限制主事实的发生时间，不裁剪替换链。同时提供时须满足 `since < before`。例如按上海时间读取 2026 年 12 月，可传 `since=2026-11-30T16:00:00Z` 和 `before=2026-12-31T16:00:00Z`。

将响应的 `next_cursor` 作为 `cursor` 加载更早页，将 `prev_cursor` 作为 `prev_cursor` 加载更新页。两者互斥，无对应方向记录时该游标为 `null`。续页须保留原 `since`、`before`、`calendar_only` 和 `include_sensitive`，可调整 `limit`。筛选条件绑定到游标，避免翻页越界，参见 [AIP-158](https://google.aip.dev/158)。

`GET /v1/spaces/{space_id}/timeline/months` 接受 `include_sensitive` 和 `calendar_only`（均默认 `false`），返回按空间固定时区归组、倒序去重的自然月，例如 `{"months":["2026-12","2026-10"]}`。月份索引单独读取，避免每次续页都对整个空间做月份聚合。

任务的事实变更和事实的有效期变更通过端点索引中的 `fact-changes` 和 `changes` 接口查询。审计记录包含变更前后的有效期和截止归因；行为细节见[记忆引擎架构](../architecture/memory.md#事实生命周期)。

## 事实与原文

`GET /v1/spaces/{space_id}/facts/{fact_id}` 在召回证据字段之外返回：

| 字段 | 含义 |
| --- | --- |
| `created_at` | 服务受理该事实对应写入请求的时间 |
| `expired_at` | 首次记录截止的时间；尚无截止时为空 |
| `sensitive` | 事实是否带敏感标记 |
| `source` | `extracted` 或 `manual` |
| `labels` | 标签数组 |

`GET /v1/spaces/{space_id}/messages/{message_id}` 返回：

| 字段 | 含义 |
| --- | --- |
| `message_id` | 原文 ID |
| `session_id` | 所属会话 |
| `role` | `user` 或 `assistant` |
| `content` | 原文正文 |
| `sent_at` | 发言时间；未知时为空 |
| `created_at` | 服务受理该消息对应写入请求的时间 |

召回证据中的 `relation` 非空时，包含 `subject_entity_id`、`predicate` 和 `object_entity_id`。

## 错误响应

HTTP 错误使用 `application/problem+json`。客户端按 `status` 和 `code` 处理，字段校验失败时可查看 `errors` 中的位置和错误码。排查时记录正文的 `request_id` 或响应头 `X-Request-ID`。

```json
{
  "type": "about:blank",
  "title": "Conflict",
  "status": 409,
  "detail": "该幂等键已用于不同的会话或消息批次。",
  "code": "idempotency_conflict",
  "request_id": "…"
}
```

422 响应额外包含 `errors`：

```json
{
  "type": "about:blank",
  "title": "Unprocessable Entity",
  "status": 422,
  "detail": "请求字段未通过校验。",
  "code": "invalid_request",
  "request_id": "…",
  "errors": [
    {"location": "body", "path": "/messages/0/role", "code": "invalid_value"}
  ]
}
```


| HTTP 状态 | 常见错误码                                                                                           | 处理方式                                                              |
| ----------- | ------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------- |
| 400       | `invalid_json`、`unexpected_body`                                                                    | 修正 JSON 或按接口要求发送空正文。                                    |
| 401       | `invalid_api_key`                                                                                    | 核对 Bearer 密钥是否有效。                                            |
| 404       | `space_not_found`、`session_not_found`、`operation_not_found`、`fact_not_found`、`message_not_found` | 核对资源 ID、所属空间和账号权限。                                     |
| 409       | `write_erased` | 会话或原写入已擦除。新写入使用新会话和新键。 |
| 409       | `idempotency_conflict`                                                                               | 恢复原批次时复用原参数。新批次使用新键。                              |
| 409       | `last_space_required`                                                                               | 账号只剩一个空间。需要移除内容时，使用清空空间操作。                  |
| 413 / 415 | `request_too_large`、`unsupported_media_type`                                                        | 缩小请求体，或为 JSON 正文设置正确媒体类型。                          |
| 422       | `invalid_request`、`invalid_cursor`                                                                  | 按错误字段修正请求，续页沿用原筛选条件。                              |
| 500       | `internal_error`                                                                                     | 记录 `request_id`，检查服务日志。                                     |
| 502       | `inference_failed`                                                                                   | 检查模型服务和推理响应。                                              |
| 503       | `remember_queue_full`                                                                                | 退避后用原请求和幂等键重试。                                          |
| 503       | `write_models_unavailable`、`embedding_not_configured`、`reranker_not_configured`                    | 按[模型配置参考](model-configuration.md#应用配置并验收)核对对应角色。 |
| 503       | `commit_outcome_unknown`                                                                             | `remember` 提交结果不明时，用原请求和幂等键重放。                     |
| 503       | `database_unavailable`、`database_not_ready`                                                         | 按运维指南检查数据库与迁移账本。                                      |

调试单个请求时，可直接用 `curl -sS -i` 带上相同的请求头和正文，查看响应头和错误正文。部署相关的检查命令及常见故障见[自托管部署与运维](../../deploy/README.md#常见故障)。

## 相关文档

- [快速开始](../../README.zh-CN.md#快速开始)：启动服务、签发 API 密钥并跑通写入和召回。
- [TypeScript SDK](../../clients/typescript/README.md)：在 Node.js 中写入、召回并追溯原文。
- [记忆引擎架构](../architecture/memory.md)：事实时间轴、原文来源、召回和擦除的一致性边界。
- [数据生命周期指南](../guides/data-lifecycle.md)：删除事实、擦除会话、清空或删除空间。
- [模型配置参考](model-configuration.md)：补全、嵌入和重排端点。
- [自托管部署与运维](../../deploy/README.md)：部署、备份、密钥轮换和故障排查。
