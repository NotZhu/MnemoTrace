import { MnemoTraceClient, OperationWaitTimeout } from '../src/index'
import type { FactListQuery, OperationHandle, OperationResponse, RecallRequest, TerminalOperation } from '../src/index'
import type { operations } from '../src/generated/openapi'

const client = new MnemoTraceClient({ baseUrl: 'http://127.0.0.1:8000', apiKey: 'synthetic-key' })
const request: RecallRequest = {
  query: '默认导出格式',
  filters: { labels: ['technology'], source: 'extracted' },
  include_source_messages: true,
  source_top_k: 1,
}

async function checkTypes(spaceId: string): Promise<TerminalOperation> {
  const session = await client.createSession(spaceId)
  const { handle, operation } = await client.remember(
    spaceId, { session_id: session.session_id, messages: [{ role: 'user', content: '默认导出 CSV。' }] },
    { idempotencyKey: 'synthetic-write-1' },
  )
  const options = { idempotencyKey: 'synthetic-auto' }
  await client.remember(spaceId, { messages: [{ role: 'user', content: '新会话' }] }, options)
  // @ts-expect-error 会话标识只能在请求对象中传入
  await client.remember(spaceId, session.session_id, [], options)
  // @ts-expect-error 不提供旧的来源定位字段
  await client.remember(spaceId, { source_id: 'legacy', messages: [] }, options)
  const saved: OperationHandle = handle
  const operationQuery = {
    status: 'succeeded',
    session_id: session.session_id,
    limit: 10,
  } satisfies NonNullable<operations['listOperations']['parameters']['query']>
  const operationsPage = await client.listOperations(spaceId, operationQuery)
  if (operationsPage.next_cursor) {
    await client.listOperations(spaceId, { ...operationQuery, cursor: operationsPage.next_cursor })
  }
  const auditQuery = {
    include_sensitive: false,
  } satisfies NonNullable<operations['listOperationFactChanges']['parameters']['query']>
  const audit = await client.listOperationFactChanges(saved, auditQuery)
  const factId = audit.items[0]?.fact_id
  if (factId) await client.listFactChanges(spaceId, factId, auditQuery)
  await client.listSessionMessages(spaceId, session.session_id, { limit: 10 })
  const factQuery: FactListQuery = {
    state: 'current',
    labels: ['technology', 'professional_details'],
    source: 'extracted',
  }
  const facts = await client.listFacts(spaceId, factQuery)
  if (facts.next_cursor) {
    await client.listFacts(spaceId, { ...factQuery, cursor: facts.next_cursor })
  }
  const queued: OperationResponse = operation
  if (queued.status === 'succeeded' && queued.message_ids?.[0]) {
    await client.getMessage(spaceId, queued.message_ids[0])
  }
  await client.recall(spaceId, { ...request, rerank: false })
  // @ts-expect-error 事实字符预算由应用层决定
  await client.recall(spaceId, { ...request, max_evidence_chars: 600 })
  // @ts-expect-error 原文字符预算由应用层决定
  await client.recall(spaceId, { ...request, max_source_chars: 8000 })
  // @ts-expect-error 问答使用固定事实预算
  client.answer(spaceId, { ...request, max_evidence_chars: 600 })
  // @ts-expect-error 问答使用固定原文预算
  client.answer(spaceId, { ...request, max_source_chars: 8000 })
  try {
    return await client.waitOperation(saved)
  } catch (error) {
    if (error instanceof OperationWaitTimeout) await client.getOperation(error.handle)
    throw error
  }
}

void checkTypes
