# MnemoTrace

**Long-term memory for LLM agents. Every fact carries a time and a source.**

[English](README.md) · [简体中文](README.zh-CN.md)

[![Backend CI](https://github.com/NotZhu/MnemoTrace/actions/workflows/backend-ci.yml/badge.svg?branch=main)](https://github.com/NotZhu/MnemoTrace/actions/workflows/backend-ci.yml)
[![CI](https://github.com/NotZhu/MnemoTrace/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/NotZhu/MnemoTrace/actions/workflows/ci.yml)
[![License: AGPL-3.0-only](https://img.shields.io/badge/license-AGPL--3.0--only-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](pyproject.toml)

MnemoTrace is an open-source, self-hosted memory engine for LLM agents. It
turns conversation history into facts that record **when they were true** and
**which messages support them**, so an agent can answer both “what is true
now?” and “what did we believe last month, and why?”

Applications write messages with `remember`; a background worker extracts facts,
reconciles them with existing facts, and commits the result. Before answering,
the application calls `recall` for the facts that apply at the requested time,
with validity intervals and source message IDs.

> **Status:** `0.1.0` (pre-1.0). The HTTP API, storage schema, and configuration
> may change without backward-compatibility guarantees. See
> [Project status](#project-status).

## Contents

- [When a correction arrives later](#when-a-correction-arrives-later)
- [Three questions](#three-questions)
- [Architecture](#architecture)
- [Quickstart](#quickstart)
- [Use the API](#use-the-api)
- [Documentation](#documentation)
- [Development checks](#development-checks)
- [Project status](#project-status)
- [Contributing](#contributing)
- [License](#license)

## When a correction arrives later

On October 1, a user says: “Starting today, I take the subway to work on
weekdays.” On November 3, in another session, they say: “I switched to biking
starting November 1.”

MnemoTrace accepts the November 3 write and records the biking fact as valid from
November 1. The write is recorded on November 3; the change is effective on
November 1. The subway fact ends on November 1 but is not deleted.

| `GET /facts` with `as_of` | Returns                      | Evidence           |
| ------------------------- | ---------------------------- | ------------------ |
| October 31                | Takes the subway on weekdays | October 1 message  |
| November 1                | Bikes to work on weekdays    | November 3 message |

Both answers remain available with their validity intervals and
`source_message_ids`: `recall` surfaces the full timeline so the agent or
`answer` can resolve time against `reference_time`, while `GET /facts` with
`as_of` returns an exact point-in-time slice. The three questions below explain
how that works; a fourth covers deletion.

## Three questions

**“What did they say last month?”**

Each space has a fixed IANA time zone. The console uses it for calendar dates.
HTTP and the TypeScript SDK return business timestamps in UTC with an explicit
precision. MCP returns the same instants with the space’s local offsets.
A plan appears on the timeline when it was made. Its execution dates belong
to its separate `schedule`.

Facts store business validity (`valid_at` / `invalid_at`) separately from
record time (`created_at` / `expired_at`). In the example above, the November
correction does not rewrite the October 31 record; the old fact keeps its ID
and validity interval, and the audit trail records the change. `recall` returns
relevant facts across the timeline with their validity intervals and uses
`reference_time` as the query clock, while `GET /facts` with `as_of` filters to
an exact point in time.

**“Where did this conclusion come from?”**

Every extracted fact is linked to the messages that produced it. `recall` returns
`source_message_ids` that point to the original messages, and the audit API shows
the interval before and after each change and which fact triggered the close.

**“The write timed out. Will it be duplicated?”**

`remember` persists the job before calling a model. Replaying the same request
with the same `Idempotency-Key` returns the original job; it does not write
twice. If a worker crashes, its lease expires and another worker can claim the
job if attempts remain. Messages, fact changes, and job status commit in one
transaction.

**One more: what happens when a user asks for deletion?**

Erasing a session removes its message references. Extracted facts with
remaining sources stay available. The four deletion scopes (fact, session, space
purge, space deletion) are described in the
[data lifecycle guide](docs/guides/data-lifecycle.md).

The first three questions correspond to business-time intervals (`reference_time`
/ `as_of`), `source_message_ids`, and `Idempotency-Key`; the regression tests for
writes, fact lifecycle, and erasure are listed in the
[memory engine architecture](docs/architecture/memory.md#验证依据).

## Architecture

MnemoTrace has two long-running processes and one database: the API accepts
writes and serves queries; the worker does model work; both share PostgreSQL with
pgvector.

```mermaid
flowchart LR
    App["Application or agent"] -->|"remember, recall"| API["HTTP API"]
    API -->|"jobs, facts, evidence"| DB[("PostgreSQL + pgvector")]
    Worker["Write worker"] -->|"claim jobs, publish facts"| DB
    Worker -->|"extract"| LLM["Completion model"]
    Worker -->|"adjudicate"| Decision["Jev Noul"]
    Worker -->|"fact embeddings"| Embed["Embedding service"]
    API -->|"query embeddings"| Embed
    API -->|"rerank (optional)"| Rank["Rerank service"]
```

**Write path.** The API persists a write job and returns `202`. The worker claims
the job, extracts facts, and compares candidates outside the space write lock.
Before publishing, it rechecks fact versions, erasure state, and the session
under the lock. It then commits messages, fact changes, and job status in one
transaction.

**Read path.** Build a visible candidate set for the space and time, fuse
lexical, vector, and optional graph rankings with Reciprocal Rank Fusion (RRF),
optionally rerank, and return up to `top_k` facts. Answer generation and MCP recall also apply a [context budget](docs/reference/http-api.md#召回选项).

Core objects: a **space** scopes memory and access; a **session** groups ordered
messages. A **fact** has a subject, predicate, object, validity interval, and
source message references. An **operation** is a write job.

Models extract and judge; the backend owns authorization, time, evidence, and
transactions. The data model, concurrency details, and consistency boundaries are
in the [memory engine architecture](docs/architecture/memory.md).

## Quickstart

Run the commands below from the repository root. The bundled deployment targets
Docker Compose 2.30 or later and requires completion, System One decision,
and embedding endpoints.

| Requirement | Notes |
| --- | --- |
| Docker Compose 2.30+ | Required by the bundled deployment. |
| Decision endpoint | System One with Jev Noul. |
| Completion and embedding endpoints | OpenAI-compatible Chat Completions and Embeddings. |
| `uv` | Runs the smoke test and the development checks. |
| Reranker (optional) | Cohere v2-compatible endpoint. |

1. Configure the database and model endpoints. Use an empty database volume for
   the first deployment.

   ```sh
   cp deploy/.env.example .env
   cp deploy/.env.models.example deploy/.env.models
   ```

   Set `MNEMOTRACE_DB_PASSWORD` in `.env` to a random hexadecimal value
   (`openssl rand -hex 32` generates one). Fill in `MNEMOTRACE_LLM_*`, `MNEMOTRACE_DECISION_*` and
   `MNEMOTRACE_EMBED_*` in `deploy/.env.models`; see
   [Model configuration](docs/reference/model-configuration.md).

2. Start the service and initialize the local account.

   ```sh
   docker compose --env-file .env -f deploy/compose.yaml up --build --wait
   docker compose --env-file .env -f deploy/compose.yaml run --rm admin issue
   ```

   The first `issue` for an account creates a space named `default` and prints a
   `token` and `default_space_id`. The database stores only a hash of the token, so keep it in a
   credential store.

3. Verify the deployment with synthetic data.

   ```sh
   MNEMOTRACE_SMOKE_TOKEN='<token>' uv run --locked python scripts/http_smoke.py
   ```

   The script writes synthetic messages, verifies that recalled evidence traces
   back to the original messages, and removes the space it created. A successful
   run prints `HTTP smoke test passed; test space removed.` If you changed the
   API port, pass the actual address with `--base-url`.

Open the [MnemoTrace console](http://127.0.0.1:3000/facts) and sign in with the issued API key.
Nginx serves the console and proxies its same-origin `/v1/` requests. SDKs and scripts
call the [API on port 8000](http://127.0.0.1:8000/v1/me) with a Bearer API key.
For production deployment, backups, key rotation, and troubleshooting, see the
[self-hosting guide](deploy/README.md).

## Use the API

The example below submits a message batch, and recalls
evidence. It assumes `curl` and Python 3; replace the placeholders with the
`token` and `default_space_id` from `admin issue`.

```bash
BASE_URL=http://127.0.0.1:8000
API_KEY='<token>'
SPACE_ID='<space_id>'

WRITE_KEY=$(python3 -c 'import uuid; print(uuid.uuid4().hex)')
OPERATION_ID=$(curl -fsS -X POST "$BASE_URL/v1/spaces/$SPACE_ID/remember" \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: $WRITE_KEY" \
  -d '{"messages":[{"role":"user","content":"Starting October 1, 2026, I take the subway to work on weekdays."}]}' \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["operation_id"])')

# Poll GET /v1/spaces/$SPACE_ID/operations/$OPERATION_ID until status is "succeeded", then:
curl -fsS -X POST "$BASE_URL/v1/spaces/$SPACE_ID/recall" \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"query":"How do I commute to work?","top_k":3}'
```

`remember` returns `202 Accepted` with `operation_id` and `session_id`. Omit `session_id` for a new conversation or supply a stable ID to create or append to one. HTTP and MCP share idempotency keys within a space. Retry with the original key and unchanged request. Poll
`GET /v1/spaces/{space_id}/operations/{operation_id}` until `status` is
`succeeded`, then call `recall`. An abridged response:

```json
{
  "evidence": [
    {
      "fact_id": "…",
      "text": "Takes the subway to work on weekdays.",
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

`source_message_ids` points to the original messages; fetch one with
`GET /v1/spaces/{space_id}/messages/{message_id}`. `valid_at` and `invalid_at`
are the business-time interval, while `degraded_reasons`, `rerank_applied`, and
`truncated` report how the result was produced.

`reference_time` sets the query clock (for `answer`, `prefer_recent`, and
replays) without cutting off historical or future facts. `filters` narrows by
source and labels, `graph` enables entity expansion, `rerank` controls the
optional reranker, and `prefer_recent` gives a small boost to recently valid
facts relative to `reference_time`. The
[HTTP API guide](docs/reference/http-api.md#召回选项) covers the full request
contract, idempotent retry, pagination, and error codes. For Node.js, the
repository includes a [TypeScript SDK](clients/typescript/README.md).

## Documentation

The detailed guides are currently written in Simplified Chinese; English
translations are welcome.

| Task | Guide |
| --- | --- |
| Integrate over HTTP | [HTTP API v1](docs/reference/http-api.md) |
| Use the TypeScript SDK | [TypeScript SDK](clients/typescript/README.md) |
| Self-host, back up, rotate keys | [Self-hosting](deploy/README.md) |
| Understand the data model and consistency boundaries | [Memory engine architecture](docs/architecture/memory.md) |
| Browse all documentation | [Documentation index](docs/README.md) |

The full index also covers model configuration, data lifecycle, and evaluation.

## Development checks

```sh
uv sync --locked
uv run --locked python scripts/check.py
```

`check.py` runs Ruff lint and format checks, strict mypy, and pytest. Database
integration tests use a dedicated PostgreSQL 18 instance with pgvector,
PGroonga, and the Groonga English stem filter:

```sh
MNEMOTRACE_TEST_POSTGRES_DSN='postgresql://…' uv run --locked pytest -m postgres
```

Backend CI uses the same [database image definition](deploy/Dockerfile.postgres)
as Compose. A separate workflow verifies the TypeScript SDK, console, and website builds.

## Project status

- Current version: `0.1.0` (pre-1.0). The project does not yet promise backward
  compatibility; API and schema changes may require updating clients or
  reinitializing a development database from the current baseline.
- The HTTP contract is published as an OpenAPI document
  (`GET /openapi.json`). The TypeScript SDK types are generated from it and
  checked in CI.
- `main` is the supported branch. Report vulnerabilities privately as described
  in [SECURITY.md](SECURITY.md).

## Contributing

Bug reports, feature proposals, and pull requests are welcome. Read
[CONTRIBUTING.md](CONTRIBUTING.md) for the issue and pull request workflow. Use
synthetic data in examples and logs, and remove credentials before posting.
Report security issues through the private channel in
[SECURITY.md](SECURITY.md).

## License

MnemoTrace is released under the [GNU Affero General Public License v3.0](LICENSE)
(`AGPL-3.0-only`).
