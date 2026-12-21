// 少量展示层辅助函数。客户端不做日期计算 — 服务器已渲染好人类可读的时间戳
// （bi-temporal、UTC），我们只做拆分/格式化和文本截断。

/** 将服务器时间戳（"YYYY-MM-DD HH:MM:SS"，北京时间）拆分为日期和时间两部分。
 *  旧数据/仅日期的时间戳 `time` 为 ''，调用方可选择性地渲染。 */
export function splitStamp(s: string | null | undefined): { date: string; time: string } {
  if (!s) return { date: '', time: '' }
  const i = s.indexOf(' ')
  return i === -1 ? { date: s, time: '' } : { date: s.slice(0, i), time: s.slice(i + 1) }
}

export function truncate(s: string, max = 140): string {
  if (!s) return ''
  return s.length > max ? `${s.slice(0, max - 1)}…` : s
}

/** 将 RFC 3339 时间戳格式化为本地 YYYY/MM/DD HH:MM:SS，解析失败时回退原值。 */
export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return ''
  const parsed = Date.parse(iso)
  if (!Number.isFinite(parsed)) return iso
  const date = new Date(parsed)
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${date.getFullYear()}/${pad(date.getMonth() + 1)}/${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

/** 将 RFC 3339 时间戳格式化为本地 YYYY/MM/DD，解析失败时回退原值。 */
export function formatDate(iso: string | null | undefined): string {
  if (!iso) return ''
  const formatted = formatDateTime(iso)
  return formatted === iso ? iso : formatted.slice(0, 10)
}

/** 统一格式化记忆来源读取错误，优先展示请求级异常，其次展示部分条目失败计数。 */
export function formatSourceLoadError(
  error: Error | null | undefined,
  failedCount: number,
  partialFailedText: (count: number) => string,
): string | null {
  if (error) return `来源读取失败：${error.message}`
  return failedCount ? partialFailedText(failedCount) : null
}
