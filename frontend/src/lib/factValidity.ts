import type { FactItem } from './api'

export type FactValidity = 'current' | 'upcoming' | 'expired'

export function factTimestamp(iso: string): bigint {
  // API 时间精确到微秒，Date.parse 会截去毫秒以下的位数。
  const fraction = /\.\d{3}(\d{1,3})/.exec(iso)?.[1] ?? ''
  return BigInt(Date.parse(iso)) * 1000n + BigInt(fraction.padEnd(3, '0'))
}

export function factValidity(fact: FactItem, evaluatedAt: bigint): FactValidity {
  if (fact.invalid_at !== null && factTimestamp(fact.invalid_at.value) <= evaluatedAt) return 'expired'
  if (fact.valid_at !== null && factTimestamp(fact.valid_at.value) > evaluatedAt) return 'upcoming'
  return 'current'
}
