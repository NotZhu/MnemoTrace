# MCP 接入与部署

MnemoTrace 通过 Streamable HTTP 提供 MCP，支持协议 `2026-07-28` 和 `2025-11-25`，可接入 Codex、Claude Code 和支持配置 Bearer 请求头的客户端。每个端点 URL 指定一个空间。所有工具共用现有 PostgreSQL、记忆引擎和写入 worker。

## 自托管配置

MCP 需要包含其表和字段的数据库基线。已有部署启用前，按[旧卷校验流程](../../deploy/README.md#判断旧卷能否复用)核对迁移账本。如果旧卷已应用旧版初始迁移，使用新的 Compose 项目和空卷初始化，保留旧项目和数据库卷。

按[部署指南](../../deploy/README.md)启动实例，并初始化用于 MCP 的账号。为 MCP 单独生成随机令牌，例如使用 `openssl rand -hex 32`。同一 Bearer 令牌可用于 `MNEMOTRACE_MCP_OWNER_ID` 名下各空间的 MCP 端点，各空间按自己的工具白名单授权。需要将令牌限定在一个空间时，可使用仅拥有该空间的独立账号。把令牌交给部署端和接入客户端各自的密钥管理环境。


| API 环境变量                   | 说明                                                                                                 |
| -------------------------------- | ------------------------------------------------------------------------------------------------------ |
| `MNEMOTRACE_MCP_MODE`          | 默认 `disabled`。远程用 `bearer`。开发者在本机直接启动 API 时可显式选 `loopback`。                   |
| `MNEMOTRACE_MCP_OWNER_ID`      | 已存在的账号 ID，可通过 `GET /v1/me` 查到。现有管理员 CLI 默认账号为 `owner`。                       |
| `MNEMOTRACE_MCP_ORIGIN`        | 客户端访问 API 的完整来源，例如 `https://memory.example.com`。回环开发可用 `http://127.0.0.1:8000`。 |
| `MNEMOTRACE_MCP_AUTH_TOKEN`    | Bearer 模式必填。至少 32 个可见 ASCII 字符。轮换时更新部署和客户端配置并重启 API。                   |
| `MNEMOTRACE_MCP_ENABLED_TOOLS` | 部署级工具白名单。省略或设为空字符串时使用默认工具集，即下表中的全部工具。                           |

Compose 的 Nginx 会转发 `/mcp/`。外层 HTTPS 代理保留原始 `Host`、`Authorization` 和 MCP 请求头，转发到主机回环上的控制台端口。回环免认证模式仅用于直接连接 `127.0.0.1` 或 `::1` 上的原生 API 进程，服务端拒绝代理转发头。启用前从回环/内网地址确认 API 健康，并使用真实 HTTPS 地址验收客户端。

使用现有账号凭据调用 `PATCH /v1/spaces/{space_id}` 配置空间。以下示例设置空间说明，并将空间白名单设为 `recall` 和 `get_fact`。

```json
{
  "mcp_enabled_tools": ["recall", "get_fact"],
  "mcp_instructions": "回答涉及既有约定的问题前，先召回此空间的事实。"
}
```

有效工具取部署和空间白名单的交集，禁用的工具既不列出也不可调用。空间字段的继承和清除规则见 [HTTP 空间配置](http-api.md#空间配置)。说明交给客户端解释，服务端独立执行权限校验。

## 配置客户端

把示例 URL 中的空间标识换成控制台或 HTTP API 返回的 `space_id`。在启动客户端的环境里设置 `MNEMOTRACE_MCP_AUTH_TOKEN`。

Codex `config.toml`：

```toml
[mcp_servers.mnemo_project]
url = "https://memory.example.com/mcp/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/"
bearer_token_env_var = "MNEMOTRACE_MCP_AUTH_TOKEN"
```

Claude Code MCP JSON 配置：

```json
{
  "mcpServers": {
    "mnemo_project": {
      "type": "http",
      "url": "https://memory.example.com/mcp/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/",
      "headers": { "Authorization": "Bearer ${MNEMOTRACE_MCP_AUTH_TOKEN}" }
    }
  }
}
```

## 工具与恢复


| 工具                               | 行为                                                                                                                                                                                            |
| ------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `remember`                         | 持久接收 `messages` 和 `idempotency_key`，返回任务 ID 和会话 ID。可选 `session_id` 在同一空间内标识会话，复用时追加。省略时每次逻辑写入创建一个会话。                                                      |
| `get_operation`、`list_operations` | 读取或分页查找写入任务。可按状态和会话筛选任务列表。                                                                                                                                            |
| `recall`                           | 沿完整时间线召回事实证据，支持通过 `reference_time` 指定查询参考时刻，可用 `prefer_recent=true` 提升近期生效事实。只读召回不强化显著度，`degraded_reasons` 列出全部降级原因。默认返回事实证据、有效期和来源消息 ID。设 `include_source_messages=true` 附带整条原文，只有开启后才能指定 `source_top_k`。正文预算遵循[召回选项](http-api.md#召回选项)。默认原文为 `null`。过滤敏感事实后，原文仍可能包含其他敏感内容。 |
| `get_fact`                         | 传入 `fact_id` 查证一条可见事实，返回详情、有效期和来源消息 ID。                                                                                                                                |
| `list_sessions`、`get_session`     | 分页查找会话和查证。会话详情开启 `include_messages=true` 后才可指定 `limit`（1–20，默认 10）和非空 `cursor`。关闭时可省略游标或传 `null`。                                                                                                                         |
| `delete_fact`、`erase_session`     | 删除一条事实或擦除一个会话。擦除会话同时处理关联的原文、任务及失去全部来源的事实。见[数据生命周期](../guides/data-lifecycle.md)。                                                               |

[会话和幂等规则](http-api.md#提交写入)与 HTTP 一致，同一空间可跨入口重试。首次省略 ID 时重试也要省略。同一次写入超时或断线时，重发原消息、原 `session_id` 和原 `idempotency_key`。已经拿到任务 ID 后查询该任务，`succeeded` 表示数据库已提交。

会话擦除或空间清空后，用原幂等键重放已擦除的写入会返回 `write_erased`。如果用新幂等键写入已擦除的 `session_id`，服务也会拒绝写入。队列已满或写入模型未配置时，服务可能先返回 `remember_queue_full` 或 `write_models_unavailable`。标识摘要的保留期限见 [写入重放记录](../guides/data-lifecycle.md#写入重放记录)。

擦除工具带破坏性注解，其调用日志记录账号、空间、有效目标 ID、请求 ID 和操作结果。常规工具调用日志记录空间、请求 ID、结果和延迟。部署方可全局禁用擦除，也可限制到指定空间。每个 API 进程的 MCP 请求共享限流，超限返回 `429` 和 `Retry-After`。

单空间接入、工具配置和擦除日志参考 Hindsight OSS 的实现。HTTP 传输和工具结构遵循 MCP 规范。[Hindsight OSS MCP](https://hindsight.ai/oss/developer/mcp-server) · [MCP 规范](https://modelcontextprotocol.io/specification/2026-07-28)
`recall` 与 `get_fact` 的 `valid_at`、`invalid_at` 及 `schedule` 各时间字段均为 `{value, precision}` 或 `null`。业务时间带空间当地的 RFC 3339 偏移。例如上海的出差执行日为 `{"value":"2026-06-20T00:00:00+08:00","precision":"DAY"}`，对应 HTTP 的 `2026-06-19T16:00:00Z`。当地时间越界或历史偏移无法用整分钟表示时保留 UTC。消息和系统时间沿用 HTTP 表达。

MnemoTrace 的任务重放、证据和时间语义见 [HTTP API](http-api.md)。

## 协议回归

后端 CI 在专用 PostgreSQL 实例上运行 MCP 集成测试和官方 Conformance 的无状态协议场景。诊断工具只在测试进程中注册。本地复跑时，请设置 `MNEMOTRACE_TEST_POSTGRES_DSN` 指向独立测试实例，并提供 Node.js 22 和 npm。

```bash
MNEMOTRACE_RUN_MCP_CONFORMANCE=1 uv run --locked pytest -s tests/postgres/test_mcp_protocol.py
```
