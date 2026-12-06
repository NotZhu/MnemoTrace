import { create } from 'zustand'
import type { components } from '../../../clients/typescript/src/generated/openapi'
import { useQueryErrors } from './queryErrors'

// 清除旧版落盘的凭证。浏览器会话由服务端 Cookie 管理。
try {
  if (typeof window !== 'undefined') window.localStorage.removeItem('mnemotrace.auth')
} catch { /* 浏览器限制存储访问时，仍可检查 Cookie。 */ }

export type ConsoleAccount = components['schemas']['ConsoleSessionResponse']

type AuthStatus = 'checking' | 'unavailable' | 'anonymous' | 'authenticated'

export type AuthSession = Readonly<{
  consoleSessionId: string | null
  ownerId: string | null
  spaceId: string | null
  epoch: number
}>

interface AuthState extends AuthSession {
  status: AuthStatus
  selectSpace: (spaceId: string) => void
  setSession: (account: ConsoleAccount, spaceId?: string) => void
  clearSession: (status: Exclude<AuthStatus, 'authenticated'>) => void
}

export const useAuth = create<AuthState>((set) => ({
  status: 'checking',
  consoleSessionId: null,
  ownerId: null,
  spaceId: null,
  epoch: 0,
  selectSpace: (spaceId) => set(state => state.status !== 'authenticated' || state.spaceId === spaceId
    ? state : { spaceId, epoch: state.epoch + 1 }),
  setSession: (account, spaceId = account.default_space_id) => {
    useQueryErrors.getState().clear()
    set(state => ({
      status: 'authenticated',
      consoleSessionId: account.console_session_id,
      ownerId: account.owner_id,
      spaceId,
      epoch: state.epoch + 1,
    }))
  },
  clearSession: (status) => {
    useQueryErrors.getState().clear()
    set(state => ({ status, consoleSessionId: null, ownerId: null, spaceId: null, epoch: state.epoch + 1 }))
  },
}))

export function currentSession(): AuthSession {
  const { consoleSessionId, ownerId, spaceId, epoch } = useAuth.getState()
  return { consoleSessionId, ownerId, spaceId, epoch }
}

export function isCurrentSession(session: AuthSession): boolean {
  // epoch 随登录、登出、恢复和空间切换递增，迟到的请求不能再影响界面。
  return session.epoch === useAuth.getState().epoch
}
