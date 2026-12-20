import { useEffect, useId, useRef, useState } from 'react'
import type { KeyboardEvent, MutableRefObject } from 'react'
import { Maximize2, Minus, Plus } from 'lucide-react'
import { Spinner } from './ui'
import type { GraphData } from '../types'
import { copy as t } from '../lib/copy'
import { flushPreferences, usePreferences } from '../store/preferences'
import type { QuartzGraphController } from '../vendor/quartz/types'
import { graphViewCache } from '../vendor/quartz/view'
import { visibleGraph } from '../lib/graphVisibility'

export interface ForceGraphActions {
  centerOn(id: string): void
  fit(): void
  reset(): void
}

export function ForceGraph({ data, dataScope = '', liveOnly = false, keepIsolatedUser = true, selectedId = null, showLoading = true, onSelect, actionsRef }: {
  data: GraphData
  dataScope?: string
  liveOnly?: boolean
  keepIsolatedUser?: boolean
  selectedId?: string | null
  showLoading?: boolean
  onSelect?: (id: string | null) => void
  actionsRef?: MutableRefObject<ForceGraphActions | null>
}) {
  const host = useRef<HTMLDivElement>(null)
  const minimapRef = useRef<HTMLCanvasElement>(null)
  const controller = useRef<QuartzGraphController | null>(null)
  const settings = usePreferences((state) => state.graph)
  const viewScope = usePreferences((state) => state.activeScope)
  const [ready, setReady] = useState(false)
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)
  const visibleData = visibleGraph(data, liveOnly, keepIsolatedUser)
  const hasVisibleNodes = visibleData.nodes.length > 0
  const appliedScope = useRef(dataScope)
  const current = useRef({ data, dataScope, liveOnly, keepIsolatedUser, selectedId, onSelect, settings })
  current.current = { data, dataScope, liveOnly, keepIsolatedUser, selectedId, onSelect, settings }
  const helpId = useId()

  useEffect(() => {
    setReady(false); setError('')
    if (!viewScope) return
    const container = host.current!
    const abort = new AbortController()
    let instance: QuartzGraphController | null = null
    // 仅进入图谱页时加载 WebGL 与图谱依赖；详情选择不会重新创建画布或物理模拟。
    void import('../vendor/quartz/graph').then(async ({ createQuartzGraph }) => {
      if (abort.signal.aborted) return
      const initial = current.current
      instance = await createQuartzGraph(container, initial.data, {
        settings: initial.settings, selectedId: initial.selectedId, liveOnly: initial.liveOnly,
        keepIsolatedUser: initial.keepIsolatedUser, signal: abort.signal,
        viewCache: graphViewCache(viewScope),
        minimapCanvas: minimapRef.current,
        onSelect: (id) => current.current.onSelect?.(id),
      })
      if (abort.signal.aborted) { instance.destroy(); return }
      controller.current = instance
      if (actionsRef) {
        actionsRef.current = {
          centerOn: (id) => instance?.centerOn(id),
          fit: () => instance?.fit(),
          reset: () => instance?.reset(),
        }
      }
      instance.resize(container.clientWidth, container.clientHeight)
      appliedScope.current = initial.dataScope
      if (initial.data !== current.current.data || initial.dataScope !== current.current.dataScope) {
        instance.setData(current.current.data, { preserveView: initial.dataScope === current.current.dataScope })
        appliedScope.current = current.current.dataScope
      }
      instance.setLiveOnly(current.current.liveOnly, current.current.keepIsolatedUser)
      instance.setSelected(current.current.selectedId)
      instance.configure(current.current.settings)
      setReady(true)
    }).catch((reason: unknown) => {
      if (!abort.signal.aborted) {
        instance?.destroy(); controller.current = null
        if (actionsRef) actionsRef.current = null
        setError(reason instanceof Error ? reason.message : String(reason))
      }
    })
    const observer = new ResizeObserver(([entry]) => {
      if (entry) instance?.resize(Math.round(entry.contentRect.width), Math.round(entry.contentRect.height))
    })
    observer.observe(container)
    return () => {
      abort.abort(); observer.disconnect(); instance?.destroy(); controller.current = null
      if (actionsRef) actionsRef.current = null
      flushPreferences()
    }
  }, [attempt, viewScope, actionsRef])

  useEffect(() => {
    if (!controller.current) return
    controller.current.setData(data, { preserveView: appliedScope.current === dataScope })
    appliedScope.current = dataScope
  }, [data, dataScope])
  useEffect(() => { controller.current?.setLiveOnly(liveOnly, keepIsolatedUser) }, [liveOnly, keepIsolatedUser])
  useEffect(() => { controller.current?.setSelected(selectedId) }, [selectedId])
  useEffect(() => { controller.current?.configure(settings) }, [settings])

  function keyboard(event: KeyboardEvent<HTMLDivElement>) {
    const graph = controller.current
    if (!graph) return
    const step = event.shiftKey ? 90 : 30
    if (event.key === '+' || event.key === '=') graph.zoomBy(1.25, { smooth: true })
    else if (event.key === '-') graph.zoomBy(1 / 1.25, { smooth: true })
    else if (event.key === 'Home' || event.key === '0') graph.fit()
    else if (event.key === 'Escape') { onSelect?.(null); graph.setFocus(null) }
    else if (event.key === 'ArrowLeft') graph.panBy(step, 0, { smooth: true })
    else if (event.key === 'ArrowRight') graph.panBy(-step, 0, { smooth: true })
    else if (event.key === 'ArrowUp') graph.panBy(0, step, { smooth: true })
    else if (event.key === 'ArrowDown') graph.panBy(0, -step, { smooth: true })
    else return
    event.preventDefault()
  }

  return (
    <div className="graph-view">
      <div
        ref={host}
        className="graph-canvas"
        tabIndex={hasVisibleNodes ? 0 : -1}
        role="group"
        aria-label={t.graph.ariaLabel}
        aria-describedby={helpId}
        aria-busy={!ready && !error}
        onKeyDown={keyboard}
      />
      {showLoading && !ready && !error && (
        <div className="pointer-events-none absolute inset-0 grid place-items-center"><Spinner /></div>
      )}
      {error && (
        <div className="absolute inset-0 z-20 flex flex-col items-center justify-center gap-3 p-8 text-center text-sm">
          <p className="text-sm text-foreground">{t.graph.renderError}</p>
          <p className="max-w-lg break-words text-xs text-ghost">{error}</p>
          <button
            type="button"
            className="rounded-xl border border-line px-4 py-2 text-foreground transition hover:bg-selected"
            onClick={() => setAttempt((value) => value + 1)}
          >
            {t.graph.retry}
          </button>
        </div>
      )}
      <div
        className="graph-minimap graph-glass"
        data-visible={ready && hasVisibleNodes && !selectedId ? 'true' : 'false'}
        aria-hidden="true"
      >
        <canvas ref={minimapRef} className="graph-minimap-canvas" />
      </div>
      {ready && hasVisibleNodes && !error && (
        <div className="graph-toolbar graph-glass" role="toolbar" aria-label={t.graph.viewControls}>
          <button
            type="button"
            className="graph-tool"
            aria-label={t.graph.zoomOut}
            onClick={() => controller.current?.zoomBy(1 / 1.25, { smooth: true })}
          >
            <Minus size={15} />
          </button>
          <button
            type="button"
            className="graph-tool"
            aria-label={t.graph.zoomIn}
            onClick={() => controller.current?.zoomBy(1.25, { smooth: true })}
          >
            <Plus size={15} />
          </button>
          <button
            type="button"
            className="graph-tool"
            aria-label={t.graph.fitView}
            data-tooltip={t.graph.fitView}
            data-tooltip-align="right"
            onClick={() => controller.current?.fit()}
          >
            <Maximize2 size={14} />
          </button>
        </div>
      )}
      <ul className="sr-only" aria-label={t.graph.entities}>
        {visibleData.nodes.map((node) => (
          <li key={node.id}>
            <button
              type="button"
              aria-pressed={node.id === selectedId}
              onFocus={() => controller.current?.setFocus(node.id)}
              onBlur={() => controller.current?.setFocus(null)}
              onClick={() => onSelect?.(node.id === selectedId ? null : node.id)}
            >
              {node.name}
            </button>
          </li>
        ))}
      </ul>
      <p id={helpId} className="sr-only">{t.graph.gestureHint} {t.graph.keyboardHint}</p>
    </div>
  )
}
