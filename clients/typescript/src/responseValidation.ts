import type { components } from './generated/openapi'

type Evidence = components['schemas']['EvidenceResponse']

/** 校验业务时间的 UTC 整秒格式及原始精度。 */
export function isEvidenceTime(value: unknown): value is Evidence['valid_at'] {
  if (value === null) return true
  if (typeof value !== 'object' || !('value' in value) || !('precision' in value)) return false
  return typeof value.value === 'string'
    && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/.test(value.value)
    && Number.isFinite(Date.parse(value.value))
    && new Date(value.value).toISOString() === value.value.replace('Z', '.000Z')
    && typeof value.precision === 'string'
    && ['YEAR', 'MONTH', 'WEEK', 'DAY', 'HOUR', 'MINUTE', 'SECOND'].includes(value.precision)
}

/** 校验事实类型、有效区间及计划日程的公共响应契约。 */
export function hasFactTime(value: unknown): boolean {
  if (!value || typeof value !== 'object') return false
  const item = value as Partial<Evidence>
  if (item.kind !== 'STATE' && item.kind !== 'PLAN' && item.kind !== 'EVENT') return false
  if (item.schedule !== null) {
    if (item.kind !== 'PLAN' || !item.schedule || typeof item.schedule !== 'object') return false
    const { start, end, deadline } = item.schedule
    if (![start, end, deadline].every(isEvidenceTime) || (!start && !deadline)
      || (end && (!start || start.value >= end.value))) return false
  }
  return isEvidenceTime(item.valid_at) && isEvidenceTime(item.invalid_at)
    && (!item.valid_at || !item.invalid_at || item.valid_at.value < item.invalid_at.value)
}

export function isTimeZone(zone: unknown): zone is string {
  if (typeof zone !== 'string' || !zone || /^[+-]/.test(zone)) return false
  try {
    new Intl.DateTimeFormat('en', { timeZone: zone })
    return true
  } catch {
    return false
  }
}
