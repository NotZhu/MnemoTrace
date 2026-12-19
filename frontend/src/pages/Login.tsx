import { useEffect, useRef, useState, type FormEvent } from 'react'
import { Eye, EyeOff, KeyRound, X } from 'lucide-react'

import { BrandLogo } from '../components/BrandLogo'
import { Button } from '../components/ui'
import { ThemeToggle } from '../components/ThemeToggle'

import { currentSession, isCurrentSession, useAuth } from '../store/auth'
import { api, ApiError } from '../lib/api'
import { copy as t } from '../lib/copy'
import { useHealth } from '../hooks/queries'
import { LoginMemoryGraph, type LoginGraphFeedback } from './LoginMemoryGraph'
import { LoginParticles } from './LoginParticles'
import './Login.css'

export default function Login() {
  const setSession = useAuth((s) => s.setSession)
  const health = useHealth()
  const keyInput = useRef<HTMLInputElement>(null)
  const verification = useRef<AbortController | null>(null)
  const feedbackSeq = useRef(0)
  const lastTypingPulseAt = useRef(0)
  const [isVerifying, setIsVerifying] = useState(false)
  const [showKey, setShowKey] = useState(false)
  const [error, setError] = useState<{ message: string; invalidKey: boolean } | null>(null)
  const [shakeCount, setShakeCount] = useState(0)
  const [graphFeedback, setGraphFeedback] = useState<LoginGraphFeedback | null>(null)

  useEffect(() => () => verification.current?.abort(), [])

  const emitFeedback = (kind: LoginGraphFeedback['kind']) => {
    setGraphFeedback({ id: ++feedbackSeq.current, kind })
  }

  const triggerShake = () => {
    setShakeCount((count) => count + 1)
  }

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (verification.current) return

    // 浏览器自动填充可能不触发 change，提交时读取输入框的当前值。
    const candidateKey = keyInput.current?.value.trim()
    if (!candidateKey) {
      setError({ message: t.login.keyRequired, invalidKey: true })
      triggerShake()
      keyInput.current?.focus()
      return
    }

    const session = currentSession()
    const controller = new AbortController()
    verification.current = controller
    setIsVerifying(true)
    setError(null)
    try {
      const account = await api.loginConsoleSession(candidateKey, controller.signal)
      if (!controller.signal.aborted && isCurrentSession(session)) {
        if (keyInput.current) keyInput.current.value = ''
        const canCelebrate = typeof window !== 'undefined'
          && typeof window.matchMedia === 'function'
          && !window.matchMedia('(prefers-reduced-motion: reduce)').matches
        if (canCelebrate) {
          emitFeedback('unlock')
          await new Promise<void>((resolve) => {
            const timer = window.setTimeout(resolve, 280)
            controller.signal.addEventListener('abort', () => {
              window.clearTimeout(timer)
              resolve()
            }, { once: true })
          })
          if (controller.signal.aborted || !isCurrentSession(session)) return
        }
        setSession(account)
      }
    } catch (failure) {
      if (controller.signal.aborted || !isCurrentSession(session)) return
      if (failure instanceof ApiError && failure.detail?.code === 'invalid_api_key_format') {
        setError({ message: failure.message, invalidKey: true })
        triggerShake()
      } else if (failure instanceof ApiError && failure.status === 401) {
        setError({ message: t.login.invalidKey, invalidKey: true })
        triggerShake()
      } else if (failure instanceof ApiError && failure.status === 403 && failure.detail?.code === 'invalid_console_origin') {
        setError({ message: t.login.invalidOrigin, invalidKey: false })
        triggerShake()
      } else {
        setError({ message: t.login.verificationUnavailable, invalidKey: false })
        triggerShake()
      }
    } finally {
      verification.current = null
      if (!controller.signal.aborted) setIsVerifying(false)
    }
  }

  const notice = health.isPending ? t.login.serviceChecking
    : !health.isError && health.data?.status === 'ready' ? t.login.keyPrompt
      : t.login.serviceUnavailable

  return (
    <div className="login-page relative grid min-h-screen place-items-center px-4">
      <LoginParticles />
      <ThemeToggle reveal className="absolute right-8 top-4 z-10" />

      <div className="login-shell w-full animate-fade-up">
        <section className="login-overview">
          <LoginMemoryGraph feedback={graphFeedback} verifying={isVerifying} />
          <div className="login-brand">
            <span className="login-memory-icon" aria-hidden="true">
              <BrandLogo />
            </span>
            <div>
              <div className="login-brand-name">{t.meta.brand}</div>
              <div className="login-brand-subtitle">{t.nav.consoleSub}</div>
            </div>
          </div>
          <h1 className="login-title">{t.login.title}</h1>
          <p className="login-intro text-ghost">{t.login.subtitle}</p>
        </section>

        <form onSubmit={submit} noValidate className="login-card" aria-label={t.login.title} aria-busy={isVerifying}>
          <p id="login-key-notice" className="login-notice text-ghost" aria-live="polite">
            {notice}
          </p>
          <div className="login-key-label">
            <label className="sr-only" htmlFor="login-api-key">{t.login.keyLabel}</label>
            <div
              className={
                shakeCount > 0 && error
                  ? `login-key-field ${shakeCount % 2 === 1 ? 'login-key-field-shake-a' : 'login-key-field-shake-b'}`
                  : 'login-key-field'
              }
              data-invalid={error?.invalidKey ? 'true' : undefined}
            >
              <KeyRound className="h-4 w-4 text-ghost" />
              <input
                id="login-api-key"
                ref={keyInput}
                type="text"
                data-masked={!showKey ? 'true' : undefined}
                autoComplete="off"
                autoCorrect="off"
                autoCapitalize="off"
                spellCheck={false}
                required
                disabled={isVerifying}
                aria-describedby={error ? 'login-key-notice login-key-error' : 'login-key-notice'}
                aria-invalid={error?.invalidKey ?? false}
                className="w-full bg-transparent py-2.5 text-sm outline-none placeholder:text-ghost/70"
                placeholder={t.login.placeholder}
                onChange={(event) => {
                  setError(null)
                  const now = typeof performance !== 'undefined' ? performance.now() : Date.now()
                  if (event.target.value && now - lastTypingPulseAt.current >= 140) {
                    lastTypingPulseAt.current = now
                    emitFeedback('typing')
                  }
                }}
              />
              <button
                type="button"
                className="login-toggle-key"
                disabled={isVerifying}
                aria-label={showKey ? t.login.hideKey : t.login.showKey}
                aria-pressed={showKey}
                onClick={() => setShowKey(!showKey)}
              >
                {showKey ? <EyeOff aria-hidden="true" /> : <Eye aria-hidden="true" />}
              </button>
              <button
                type="button"
                className="login-clear-key"
                disabled={isVerifying}
                aria-label={t.login.clearKey}
                onClick={() => {
                  const input = keyInput.current
                  if (!input) return
                  input.value = ''
                  setShowKey(false)
                  setError(null)
                  input.focus()
                }}
              >
                <X aria-hidden="true" />
              </button>
            </div>
          </div>
          {error && (
            <p id="login-key-error" role="alert" className="mt-3 text-sm text-brand-rose">
              {error.message}
            </p>
          )}
          <Button type="submit" className="login-submit w-full" loading={isVerifying}>
            {isVerifying ? t.login.verifying : t.login.submit}
          </Button>
        </form>
      </div>
    </div>
  )
}
