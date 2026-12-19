import { useEffect, useState, type ButtonHTMLAttributes, type ReactNode } from 'react'
import { AlertTriangle, Inbox, Loader2 } from 'lucide-react'

/* ---------- 工具函数 ---------- */
export function cx(...parts: Array<string | false | null | undefined>): string {
  return parts.filter(Boolean).join(' ')
}

/* ---------- Button ---------- */
type Variant = 'primary' | 'ghost' | 'danger'
interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: Variant
  loading?: boolean
}
export function Button({ variant = 'primary', loading, className, children, disabled, ...rest }: ButtonProps) {
  const cls = variant === 'primary' ? 'btn-primary' : variant === 'danger' ? 'btn-danger' : 'btn-ghost'
  return (
    <button className={cx(cls, className)} disabled={disabled || loading} {...rest}>
      {loading && <Loader2 className="h-4 w-4 animate-spin" />}
      {children}
    </button>
  )
}

/* ---------- PageHeader ---------- */
export function PageHeader({
  title,
  actions,
}: {
  title: ReactNode
  actions?: ReactNode
}) {
  // 无操作栏时不占据页面空间，也取消父级 space-y 给下一项添加的顶部间距。
  if (!actions) return <h1 className="sr-only [&+*]:!mt-0">{title}</h1>

  return (
    <div className="mb-6 flex flex-wrap items-center justify-end gap-3">
      {/* 导航已显示页名；保留屏幕阅读器的页面标题，避免视觉上的重复。 */}
      <h1 className="sr-only">{title}</h1>
      <div className="flex items-center gap-2">{actions}</div>
    </div>
  )
}

/* ---------- Card ---------- */
export function Card({ className, children }: { className?: string; children: ReactNode }) {
  return <section className={cx('card p-5 sm:p-6', className)}>{children}</section>
}

export function CardTitle({ children, hint }: { children: ReactNode; hint?: ReactNode }) {
  return (
    <div className="mb-4 flex items-center justify-between gap-3">
      <h3 className="text-sm font-medium tracking-wide text-foreground">{children}</h3>
      {hint && <span className="text-xs text-ghost">{hint}</span>}
    </div>
  )
}

/* ---------- Badge ---------- */
export function Badge({
  children,
  tone = 'default',
}: {
  children: ReactNode
  tone?: 'default' | 'live' | 'old' | 'user' | 'cyan' | 'violet'
}) {
  const tones: Record<string, string> = {
    default: 'bg-ink-700/60 text-ghost',
    live: 'bg-brand-mint/15 text-brand-mint',
    old: 'bg-ink-700/60 text-ghost line-through',
    user: 'bg-brand-amber/15 text-brand-amber',
    cyan: 'bg-brand-cyan/15 text-brand-cyan',
    violet: 'bg-brand-violet/15 text-brand-violet',
  }
  return (
    <span className={cx('inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-[11px] font-medium', tones[tone])}>
      {children}
    </span>
  )
}

const STAT_TONE_CLASSES: Record<'cyan' | 'violet' | 'mint' | 'amber', string> = {
  cyan: 'stat-tone-cyan',
  violet: 'stat-tone-violet',
  mint: 'stat-tone-mint',
  amber: 'stat-tone-amber',
}
const STAT_CARD_AUTO_RETURN_MS = 3000

/* ---------- StatCard ---------- */
export function StatCard({
  label,
  value,
  accent = 'cyan',
  meta,
  description,
  progress,
}: {
  label: string
  value: ReactNode
  accent?: 'cyan' | 'violet' | 'mint' | 'amber'
  meta?: string
  description?: string
  progress?: number
}) {
  const [flipTurns, setFlipTurns] = useState(0)
  const flipped = flipTurns % 2 === 1
  const clampedProgress = typeof progress === 'number' ? Math.max(0, Math.min(100, progress)) : null
  const toggleFlip = () => setFlipTurns((prev) => prev + 1)

  useEffect(() => {
    if (!flipped) return
    const timer = window.setTimeout(() => {
      setFlipTurns((current) => current === flipTurns ? current + 1 : current)
    }, STAT_CARD_AUTO_RETURN_MS)
    return () => window.clearTimeout(timer)
  }, [flipped, flipTurns])

  return (
    <div
      role="button"
      tabIndex={0}
      aria-pressed={flipped}
      onClick={toggleFlip}
      onKeyDown={(event) => {
        if (event.key !== 'Enter' && event.key !== ' ') return
        event.preventDefault()
        toggleFlip()
      }}
      className={cx(
        'stat-flip-scene block h-[110px] w-full cursor-pointer select-none rounded-[20px] text-left focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand-cyan',
        STAT_TONE_CLASSES[accent],
      )}
    >
      <div className="stat-flip-inner" style={{ transform: `rotateY(${flipTurns * 180}deg)` }}>
        <div className="stat-flip-face stat-flip-front flex flex-col justify-between px-[18px] py-4">
          <div className="flex items-center gap-2 text-[12.5px] font-medium text-ghost">
            <span aria-hidden="true" className="stat-flip-bar h-1.5 w-1.5 shrink-0 rounded-full" />
            <span className="truncate">{label}</span>
          </div>
          <div className="flex items-baseline justify-between gap-2">
            <span className="text-[30px] font-medium leading-none tracking-[-0.03em] tabular-nums text-slate-100">
              {value}
            </span>
            {meta && (
              <span className="truncate text-[11.5px] tabular-nums text-ghost/80">
                {meta}
              </span>
            )}
          </div>
        </div>

        <div className="stat-flip-face stat-flip-back flex flex-col justify-between px-[17px] py-3.5">
          <div className="stat-flip-accent flex items-center gap-1.5 text-xs font-semibold">
            <span aria-hidden="true" className="stat-flip-bar h-1.5 w-1.5 shrink-0 rounded-full" />
            <span className="truncate">
              {label} · <span className="tabular-nums">{value}</span>
            </span>
          </div>
          {clampedProgress !== null && (
            <div className="h-[3px] w-full overflow-hidden rounded-full bg-ink-700">
              <div
                className="stat-flip-bar stat-flip-progress h-full rounded-full"
                style={{ width: `${clampedProgress}%` }}
              />
            </div>
          )}
          {description && (
            <p className="line-clamp-2 text-xs leading-[1.55] text-ghost">
              {description}
            </p>
          )}
        </div>
      </div>
    </div>
  )
}

/* ---------- Field ---------- */
export function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <label className="block">
      <span className="label">{label}</span>
      <div className="mt-1.5">{children}</div>
    </label>
  )
}

/* ---------- 状态组件 ---------- */
let activeVisibleSpinners = 0
let lastVisibleSpinnerAt = 0

function SyncedSpinIcon() {
  // 在图标真正插入 DOM 的那一帧对齐全局时钟相位，避免跨阶段切换重建时旋转角度跳回 0°。
  const [spinDelayMs] = useState(() =>
    typeof performance !== 'undefined' ? -(Math.floor(performance.now()) % 1000) : 0,
  )
  return (
    <Loader2
      className="h-5 w-5 animate-spin"
      style={{ animationDelay: `${spinDelayMs}ms` }}
      aria-hidden="true"
    />
  )
}

export function Spinner({
  label = '正在加载…',
  delayMs = 200,
  fullArea = false,
}: {
  label?: string
  delayMs?: number
  fullArea?: boolean
}) {
  const [visible, setVisible] = useState(
    () => delayMs <= 0 || activeVisibleSpinners > 0 || Date.now() - lastVisibleSpinnerAt < 100,
  )

  useEffect(() => {
    if (visible) return
    const timer = window.setTimeout(() => setVisible(true), delayMs)
    return () => window.clearTimeout(timer)
  }, [delayMs, visible])

  useEffect(() => {
    if (!visible) return
    activeVisibleSpinners += 1
    lastVisibleSpinnerAt = Date.now()
    return () => {
      activeVisibleSpinners = Math.max(0, activeVisibleSpinners - 1)
      lastVisibleSpinnerAt = Date.now()
    }
  }, [visible])

  if (!visible) return null

  return (
    <div
      role="status"
      className={cx('flex items-center justify-center gap-2 py-12 text-ghost', fullArea && 'flex-1')}
    >
      <SyncedSpinIcon />
      {label && <span className="text-sm">{label}</span>}
    </div>
  )
}

export function EmptyState({ title, hint, icon }: { title: string; hint?: string; icon?: ReactNode }) {
  return (
    <div className="flex flex-col items-center justify-center gap-3 py-14 text-center">
      <div className="grid h-14 w-14 place-items-center rounded-2xl border border-field-line bg-icon-surface text-brand-cyan">
        <span>{icon ?? <Inbox className="h-6 w-6" />}</span>
      </div>
      <div className="text-sm font-medium text-slate-100">{title}</div>
      {hint && <div className="max-w-md text-xs leading-relaxed text-ghost">{hint}</div>}
    </div>
  )
}

export function ErrorBanner({ message, action }: { message: string; action?: ReactNode }) {
  return (
    <div role="alert" className="flex items-center gap-3 rounded-xl border border-brand-rose/30 bg-brand-rose/10 p-4 text-sm text-brand-rose backdrop-blur-md">
      <AlertTriangle className="h-5 w-5 shrink-0" />
      <span className="min-w-0 flex-1">{message}</span>
      {action}
    </div>
  )
}

export function ErrorState({ message, onRetry, isRetrying, retryLabel = '重新加载' }: {
  message: string; onRetry?: () => void; isRetrying?: boolean; retryLabel?: string
}) {
  return <ErrorBanner message={message} action={onRetry && (
    <button type="button" disabled={isRetrying} className="shrink-0 rounded-lg border border-brand-rose/30 px-2.5 py-1 text-xs disabled:cursor-wait disabled:opacity-50" onClick={onRetry}>
      {retryLabel}
    </button>
  )} />
}
