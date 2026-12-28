const formatters = new Map<string, Intl.DateTimeFormat>()

function calendar(zone: string) {
  let formatter = formatters.get(zone)
  if (!formatter) {
    formatter = new Intl.DateTimeFormat('sv-SE', {
      timeZone: zone, year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
    })
    formatters.set(zone, formatter)
  }
  return formatter
}

export function isTimeZone(zone: unknown): zone is string {
  if (typeof zone !== 'string' || !zone || /^[+-]/.test(zone)) return false
  try { calendar(zone); return true } catch { return false }
}

export function localParts(ms: number, zone: string) {
  const parts = Object.fromEntries(calendar(zone).formatToParts(ms).map(p => [p.type, p.value]))
  const { month, day, hour, minute, second } = parts
  return { year: parts.year.padStart(4, '0'), month, day, hour, minute, second }
}

export type LocalParts = ReturnType<typeof localParts>

export function monthKeyOf(year: number | string, month: number | string): string {
  return String(year).padStart(4, '0') + '-' + String(month).padStart(2, '0')
}

export function parseMonthKey(key: string): { year: number; month: number } | null {
  const match = /^(\d{4})-(\d{2})$/.exec(key)
  if (!match) return null
  return { year: Number(match[1]), month: Number(match[2]) }
}

// 用 UTC 日期表示当地年月日，仅用于日历运算，避免夏令时影响天数差。
export function calendarDate({ year, month, day }: LocalParts): Date {
  const date = new Date(0)
  date.setUTCFullYear(Number(year), Number(month) - 1, Number(day))
  return date
}

const SECONDS_PER_DAY = 86_400
export const MS_PER_DAY = SECONDS_PER_DAY * 1000

// 取跨过当地月界的第一秒。夏令时可能使当地零点重复或不存在。
export function monthStart(year: number, month: number, zone: string): string {
  const approx = new Date(0)
  approx.setUTCFullYear(year, month - 1, 1)
  const target = monthKeyOf(approx.getUTCFullYear(), approx.getUTCMonth() + 1)
  let lo = approx.getTime() / 1000 - SECONDS_PER_DAY
  let hi = lo + 2 * SECONDS_PER_DAY
  while (lo < hi) {
    const mid = Math.floor((lo + hi) / 2)
    const parts = localParts(mid * 1000, zone)
    if (monthKeyOf(parts.year, parts.month) < target) lo = mid + 1
    else hi = mid
  }
  return new Date(lo * 1000).toISOString()
}

export function isoWeek(parts: LocalParts) {
  const thursday = calendarDate(parts)
  thursday.setUTCDate(thursday.getUTCDate() + 4 - (thursday.getUTCDay() || 7))
  const year = thursday.getUTCFullYear()
  const first = new Date(thursday)
  first.setUTCMonth(0, 1)
  const week = 1 + Math.floor((thursday.getTime() - first.getTime()) / (7 * MS_PER_DAY))
  return year + '-W' + String(week).padStart(2, '0')
}
