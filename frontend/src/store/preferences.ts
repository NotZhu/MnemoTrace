import { useCallback } from 'react'
import type { Dispatch, SetStateAction } from 'react'
import { create } from 'zustand'
import { createJSONStorage, persist } from 'zustand/middleware'
import { sha256 } from '@noble/hashes/sha2.js'
import { useAuth } from './auth'
import { apiBaseUrl } from '../lib/api'
import { DEFAULT_QUARTZ_SETTINGS } from '../vendor/quartz/types'
import type { QuartzGraphSettings } from '../vendor/quartz/types'
import { savedCategories } from '../lib/categories'
import type { Category } from '../types'

export const DEFAULT_SPACE_PREFERENCES = {
  graph: { liveOnly: true, hideSensitive: true },
  facts: { state: 'current' as 'current' | 'history' | 'all', categories: [] as Category[], hideSensitive: true },
  ask: {
    topK: 15,
    sourceTopK: 0,
    asOf: '',
    hideSensitive: true,
    generateAnswer: true,
    preferRecent: false,
    graphEnabled: false,
  },
}
type SpacePreferences = typeof DEFAULT_SPACE_PREFERENCES
type Page = keyof SpacePreferences
type Field<P extends Page> = keyof SpacePreferences[P]
const STORAGE_KEY = 'mnemotrace.console.preferences'
const STABLE_SCOPE = /^space-[a-f0-9]{64}$/
const ranges = { nodeScale: [0.6, 1.8], lineWidth: [0.4, 1.6], repelForce: [0.1, 2.5],
  centerForce: [0, 1], linkDistance: [10, 160], linkForce: [0.1, 1], opacityScale: [1, 6] } as const

function record(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
}
function boolean(value: unknown, fallback: boolean) { return typeof value === 'boolean' ? value : fallback }
function number(value: unknown, min: number, max: number, fallback: number) {
  return typeof value === 'number' && Number.isFinite(value) && value >= min && value <= max ? value : fallback
}
const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/
function isoDate(value: unknown): string {
  return typeof value === 'string' && ISO_DATE.test(value) && Number.isFinite(Date.parse(`${value}T00:00:00Z`))
    ? value : ''
}
function nextValue<T>(value: SetStateAction<T>, previous: T): T {
  return typeof value === 'function' ? (value as (previous: T) => T)(previous) : value
}
export function validateGraphSettings(value: unknown): QuartzGraphSettings {
  const input = record(value), result = { ...DEFAULT_QUARTZ_SETTINGS }
  for (const key of Object.keys(ranges) as Array<keyof typeof ranges>) {
    const [min, max] = ranges[key]
    result[key] = number(input[key], min, max, result[key])
  }
  result.showArrows = boolean(input.showArrows, result.showArrows)
  result.showRelations = boolean(input.showRelations, result.showRelations)
  return result
}
function validateSpace(value: unknown): SpacePreferences {
  const input = record(value), graph = record(input.graph), facts = record(input.facts), ask = record(input.ask)
  return {
    graph: { liveOnly: boolean(graph.liveOnly, true), hideSensitive: boolean(graph.hideSensitive, true) },
    facts: {
      state: facts.state === 'current' || facts.state === 'history' || facts.state === 'all'
        ? facts.state : 'current',
      categories: savedCategories(facts.categories),
      hideSensitive: boolean(facts.hideSensitive, true),
    },
    ask: {
      topK: Number.isInteger(ask.topK)
        ? number(ask.topK, 1, 100, DEFAULT_SPACE_PREFERENCES.ask.topK)
        : DEFAULT_SPACE_PREFERENCES.ask.topK,
      sourceTopK: Number.isInteger(ask.sourceTopK) ? number(ask.sourceTopK, 0, 100, 0) : 0,
      asOf: isoDate(ask.asOf),
      hideSensitive: boolean(ask.hideSensitive, true),
      generateAnswer: boolean(ask.generateAnswer, true),
      preferRecent: boolean(ask.preferRecent, false),
      graphEnabled: boolean(ask.graphEnabled, false),
    },
  }
}
function validateSaved(value: unknown) {
  const saved = record(value), spaces: Record<string, SpacePreferences> = {}
  for (const [id, preferences] of Object.entries(record(saved.spaces))) {
    if (STABLE_SCOPE.test(id)) spaces[id] = validateSpace(preferences)
  }
  return { graph: validateGraphSettings(saved.graph), spaces }
}

let pending: string | undefined, saveTimer: ReturnType<typeof setTimeout> | undefined
export function flushPreferences() {
  if (saveTimer !== undefined) clearTimeout(saveTimer)
  saveTimer = undefined
  if (pending === undefined) return
  try { window.localStorage.setItem(STORAGE_KEY, pending) } catch { /* 本次使用仍保留内存偏好。 */ }
  pending = undefined
}
const storage = createJSONStorage(() => ({
  getItem(name: string) { try { return window.localStorage.getItem(name) } catch { return null } },
  setItem(_name: string, value: string) {
    pending = value
    if (saveTimer !== undefined) clearTimeout(saveTimer)
    saveTimer = setTimeout(flushPreferences, 150)
  },
  removeItem(name: string) { try { window.localStorage.removeItem(name) } catch { /* 存储不可用时忽略。 */ } },
}))

interface PreferencesState {
  graph: QuartzGraphSettings
  spaces: Record<string, SpacePreferences>
  activeScope: string | null
  setGraph(patch: Partial<QuartzGraphSettings>): void
  resetGraph(): void
  setSpace<P extends Page, K extends Field<P>>(page: P, field: K, value: SetStateAction<SpacePreferences[P][K]>): void
}

export const usePreferences = create<PreferencesState>()(persist((set, get) => ({
  graph: { ...DEFAULT_QUARTZ_SETTINGS }, spaces: {}, activeScope: null,
  setGraph(patch) {
    set(state => ({ graph: validateGraphSettings({ ...state.graph, ...patch }) }))
    if (patch.showRelations !== undefined || patch.showArrows !== undefined) flushPreferences()
  },
  resetGraph() { set({ graph: { ...DEFAULT_QUARTZ_SETTINGS } }); flushPreferences() },
  setSpace(page, field, value) {
    const scope = get().activeScope
    if (!scope) return
    set(state => {
      const current = state.spaces[scope] ?? DEFAULT_SPACE_PREFERENCES
      const next = nextValue(value, current[page][field])
      const updated = validateSpace({ ...current, [page]: { ...current[page], [field]: next } })
      return { spaces: { ...state.spaces, [scope]: updated } }
    })
    flushPreferences()
  },
}), {
  name: STORAGE_KEY, version: 1, storage,
  partialize: state => ({ graph: state.graph, spaces: Object.fromEntries(Object.entries(state.spaces).filter(([id]) => STABLE_SCOPE.test(id))) }),
  merge: (saved, current) => ({ ...current, ...validateSaved(saved) }),
}))

export function preferenceScopeFor(ownerId: string, server: string, spaceId: string): string {
  const hash = sha256(new TextEncoder().encode(JSON.stringify([server, ownerId, spaceId])))
  return `space-${Array.from(hash, value => value.toString(16).padStart(2, '0')).join('')}`
}
function activateScope({ ownerId, spaceId }: { ownerId: string | null; spaceId: string | null }) {
  const activeScope = ownerId && spaceId ? preferenceScopeFor(ownerId, apiBaseUrl(), spaceId) : null
  usePreferences.setState({ activeScope })
}
activateScope(useAuth.getState())
useAuth.subscribe((state, previous) => {
  if (state.ownerId !== previous.ownerId || state.spaceId !== previous.spaceId) activateScope(state)
})
if (typeof window !== 'undefined') window.addEventListener('pagehide', flushPreferences)

export function useSpacePreference<P extends Page, K extends Field<P>>(page: P, field: K):
  [SpacePreferences[P][K], Dispatch<SetStateAction<SpacePreferences[P][K]>>] {
  const value = usePreferences(state => (state.activeScope ? state.spaces[state.activeScope] : undefined)?.[page][field] ?? DEFAULT_SPACE_PREFERENCES[page][field])
  const update = useCallback((next: SetStateAction<SpacePreferences[P][K]>) => usePreferences.getState().setSpace(page, field, next), [page, field])
  return [value, update]
}
