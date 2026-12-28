import type { FactItem } from './api'
import { isoWeek, localParts, type LocalParts } from './temporal'

type BusinessTime = FactItem['valid_at']
type FactTimes = Pick<FactItem, 'kind' | 'schedule' | 'valid_at' | 'invalid_at'>

export function dateText({ year, month, day }: LocalParts) {
  return [year, month, day].join('/')
}

export function temporalStamp(value: BusinessTime, zone: string) {
  if (!value) return { full: '', timeText: '', calendar: null }
  const parts = localParts(Date.parse(value.value), zone)
  const { year, month, hour, minute, second } = parts
  let timeText: string
  switch (value.precision) {
    case 'YEAR': return { full: year + '年', timeText: '', calendar: null }
    case 'MONTH': return { full: year + '/' + month, timeText: '', calendar: null }
    case 'WEEK': return { full: isoWeek(parts), timeText: '', calendar: null }
    case 'DAY':
      timeText = ''
      break
    case 'HOUR':
      timeText = minute === '00' && second === '00' ? hour + '时' : hour + ':' + minute + '（小时精度）'
      break
    case 'MINUTE':
      timeText = hour + ':' + minute
      break
    case 'SECOND':
      timeText = [hour, minute, second].join(':')
      break
  }
  const full = dateText(parts) + (timeText ? ' ' + timeText : '')
  return { full, timeText, calendar: parts }
}

export function formatTemporal(value: BusinessTime, zone: string): string {
  return temporalStamp(value, zone).full
}

export function scheduleText(fact: FactTimes, zone: string) {
  const plan = fact.schedule
  if (!plan) return ''
  return [
    plan.start && '预定执行 ' + formatTemporal(plan.start, zone),
    plan.end && '结束（不含）' + formatTemporal(plan.end, zone),
    plan.deadline && '期限 ' + formatTemporal(plan.deadline, zone),
  ].filter(Boolean).join(' · ')
}

export function timelineText(fact: FactItem, zone: string) {
  if (fact.kind !== 'PLAN') return fact.text
  const schedule = scheduleText(fact, zone)
  return fact.text + ' · 计划成立 · ' + (schedule || '日程未知')
}

export function evidenceTime(fact: FactTimes, zone: string) {
  const label = { STATE: '状态生效', EVENT: '事件发生', PLAN: '计划成立' }[fact.kind]
  return [
    fact.valid_at ? label + ' ' + formatTemporal(fact.valid_at, zone) : fact.kind === 'PLAN' && '计划',
    fact.invalid_at && '截止（不含）' + formatTemporal(fact.invalid_at, zone),
    scheduleText(fact, zone),
  ].filter(Boolean).join(' · ')
}

export function formatDateTime(iso: string | null | undefined, zone: string): string {
  if (!iso) return ''
  const ms = Date.parse(iso)
  if (!Number.isFinite(ms)) return iso
  const parts = localParts(ms, zone)
  return dateText(parts) + ' ' + [parts.hour, parts.minute, parts.second].join(':')
}

export function formatDate(iso: string | null | undefined, zone: string): string {
  if (!iso) return ''
  const ms = Date.parse(iso)
  return Number.isFinite(ms) ? dateText(localParts(ms, zone)) : iso.slice(0, 10)
}

export function formatShortDateTime(iso: string, zone: string): string {
  const ms = Date.parse(iso)
  if (!Number.isFinite(ms)) return iso.slice(5, 16)
  const { month, day, hour, minute } = localParts(ms, zone)
  return month + '/' + day + ' ' + hour + ':' + minute
}

export function truncate(s: string, max = 140): string {
  if (!s) return ''
  return s.length > max ? `${s.slice(0, max - 1)}…` : s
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
