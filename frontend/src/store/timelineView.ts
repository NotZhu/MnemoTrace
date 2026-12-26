import { create } from 'zustand'

export type TimelineViewMode = 'calendar' | 'list'

const VIEW_MODE_KEY = 'mnemotrace.timeline.view'

function readViewMode(): TimelineViewMode {
  try {
    const saved = window.localStorage.getItem(VIEW_MODE_KEY)
    if (saved === 'list' || saved === 'calendar') return saved
  } catch { /* 存储不可用时使用默认视图。 */ }
  return 'calendar'
}

function writeViewMode(mode: TimelineViewMode) {
  try {
    window.localStorage.setItem(VIEW_MODE_KEY, mode)
  } catch { /* 忽略写入失败。 */ }
}

interface TimelineViewState {
  mode: TimelineViewMode
  setMode(mode: TimelineViewMode): void
  toggleMode(): void
}

export const useTimelineView = create<TimelineViewState>((set, get) => ({
  mode: readViewMode(),
  setMode(mode) {
    writeViewMode(mode)
    set({ mode })
  },
  toggleMode() {
    const next: TimelineViewMode = get().mode === 'calendar' ? 'list' : 'calendar'
    writeViewMode(next)
    set({ mode: next })
  },
}))
