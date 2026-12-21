import { useEffect, useId, useMemo, useRef, useState, type CSSProperties } from 'react'
import { ChevronDown, Search, SlidersHorizontal, X } from 'lucide-react'

import { EmptyState, ErrorState, PageHeader, Spinner } from '../components/ui'
import { ForceGraph } from '../components/ForceGraph'
import type { ForceGraphActions } from '../components/ForceGraph'
import { useGraph } from '../hooks/queries'
import { useDebouncedSearch } from '../hooks/useDebouncedSearch'
import { DEFAULT_SPACE_PREFERENCES, usePreferences, useSpacePreference } from '../store/preferences'
import { copy as t } from '../lib/copy'
import { formatDate, splitStamp } from '../lib/format'
import { visibleGraph } from '../lib/graphVisibility'
import type { QuartzGraphSettings } from '../vendor/quartz/types'
import type { EntityType, GraphData } from '../types'

const emptyGraph: GraphData = { nodes: [], edges: [] }
const INSPECTOR_INITIAL_RELATIONS = 24

function sliderTrackStyle(value: number, min: number, max: number): CSSProperties {
  const pct = max > min ? Math.max(0, Math.min(100, ((value - min) / (max - min)) * 100)) : 0
  return { '--slider-pct': `${pct.toFixed(1)}%` } as CSSProperties
}

/** 按指定节点提取一跳局部子图，保留双向关联边及相邻实体。 */
function localSubgraph(data: GraphData, centerId: string): GraphData {
  const neighborIds = new Set<string>([centerId])
  const edges = data.edges.filter((edge) => {
    if (edge.source === centerId || edge.target === centerId) {
      neighborIds.add(edge.source)
      neighborIds.add(edge.target)
      return true
    }
    return false
  })
  const nodes = data.nodes.filter((node) => neighborIds.has(node.id))
  return { ...data, nodes, edges }
}

export default function GraphPage() {
  const [entityTypes, setEntityTypes] = useState<EntityType[]>([])
  const [q, setQ] = useState('')
  const searchInput = useRef<HTMLInputElement>(null)
  const hudRef = useRef<HTMLDivElement>(null)
  const settingsPanelRef = useRef<HTMLElement>(null)
  const actionsRef = useRef<ForceGraphActions | null>(null)
  const [composing, setComposing] = useState(false)
  const searchQuery = useDebouncedSearch(q, composing, 500)
  const [liveOnly, setLiveOnly] = useSpacePreference('graph', 'liveOnly')
  const [hideSensitive, setHideSensitive] = useSpacePreference('graph', 'hideSensitive')
  const settings = usePreferences((state) => state.graph)
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [showAllRelations, setShowAllRelations] = useState(false)
  const [localMode, setLocalMode] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [openGroups, setOpenGroups] = useState({ filters: false, display: false, forces: false })
  const settingsId = useId()

  const { data: result, isLoading, isFetching, isPlaceholderData, isError, error, refetch } = useGraph({
    q: searchQuery.trim(),
    entity_types: entityTypes.length ? entityTypes : undefined,
    state: liveOnly ? 'current' : 'all',
    include_sensitive: !hideSensitive,
    limit: 500,
  }, { keepPreviousData: true })

  const searching = q.trim() !== searchQuery.trim()
  const data = searching ? undefined : result
  const names = useMemo(
    () => new Map(data?.nodes.map((node) => [node.id, node.name])),
    [data],
  )
  const keepIsolatedUser = !searchQuery.trim() && entityTypes.length === 0
  const visibleData = data ? visibleGraph(data, liveOnly, keepIsolatedUser) : undefined
  const selected = visibleData?.nodes.find((n) => n.id === selectedId) ?? null
  const inspectorOpen = Boolean(selected)
  const activeLocal = localMode && inspectorOpen
  const keepDisplayIsolatedUser = keepIsolatedUser && (!activeLocal || selected?.type === 'User')

  const displayData = useMemo(() => {
    if (!data) return emptyGraph
    return activeLocal && selected ? localSubgraph(data, selected.id) : data
  }, [data, activeLocal, selected])

  const displayVisible = useMemo(
    () => (data ? visibleGraph(displayData, liveOnly, keepDisplayIsolatedUser) : undefined),
    [data, displayData, liveOnly, keepDisplayIsolatedUser],
  )
  const hasGraph = (displayVisible?.nodes.length ?? 0) > 0
  const pending = searching || isLoading || isFetching || isPlaceholderData
  const settled = data && !pending && !isError
  const hasActiveFilters = Boolean(q.trim()) || entityTypes.length > 0
    || liveOnly !== DEFAULT_SPACE_PREFERENCES.graph.liveOnly
    || hideSensitive !== DEFAULT_SPACE_PREFERENCES.graph.hideSensitive
  const filteredEmpty = hasActiveFilters
  const related = selected
    ? (visibleData?.edges ?? []).filter((e) => e.source === selected.id || e.target === selected.id)
    : []

  useEffect(() => {
    const hud = hudRef.current
    if (hud) hud.inert = inspectorOpen
    const panel = settingsPanelRef.current
    if (panel) panel.inert = !settingsOpen || inspectorOpen
  }, [settingsOpen, inspectorOpen])

  useEffect(() => {
    if (!data || isError || !selectedId || selected) return
    // 截断旧图的局部空结果不能证明所选实体在新查询中不存在。
    if (settled || (isPlaceholderData && liveOnly && data.has_more === false)) {
      setSelectedId(null)
      setLocalMode(false)
    }
  }, [data, selectedId, selected, isError, settled, isPlaceholderData, liveOnly])

  function changeSetting<K extends keyof QuartzGraphSettings>(key: K, value: QuartzGraphSettings[K]) {
    usePreferences.getState().setGraph({ [key]: value })
  }

  function resetGraph() {
    usePreferences.getState().resetGraph()
    actionsRef.current?.reset()
    setSelectedId(null)
    setShowAllRelations(false)
    setLocalMode(false)
  }

  function handleSelect(id: string | null) {
    setSelectedId(id)
    setShowAllRelations(false)
    if (id) setSettingsOpen(false)
    else setLocalMode(false)
  }

  function jumpToEntity(id: string) {
    setSelectedId(id)
    setShowAllRelations(false)
    actionsRef.current?.centerOn(id)
  }

  function toggleGroup(group: 'filters' | 'display' | 'forces') {
    setOpenGroups((prev) => ({ ...prev, [group]: !prev[group] }))
  }

  return (
    <div className="graph-page">
      <PageHeader title={t.graph.title} />

      <section className="graph-workspace" aria-busy={Boolean(pending)}>
        {/* 左上角极简状态与实线/虚线图例（仅在画布有图时展示，首次加载由居中 Spinner 统一提示） */}
        {hasGraph && !isError && (
          <div className="graph-status">
            <h3>
              {pending
                ? t.graph.updating
                : t.graph.stats(displayVisible?.nodes.length ?? 0, displayVisible?.edges.length ?? 0)}
            </h3>
            {settled && data.has_more && !activeLocal && (
              <p className="mt-1 max-w-sm" role="status">{t.graph.truncated(displayVisible?.edges.length ?? 0)}</p>
            )}
            <span className="mt-1.5 flex items-center gap-3.5 text-[11px] text-ghost/85">
              <span className="inline-flex items-center gap-1.5">
                <span className="h-px w-4 bg-ghost/65" /> {t.graph.legendLive}
              </span>
              <span className="inline-flex items-center gap-1.5">
                <span className="h-px w-4 border-t border-dashed border-ghost/65" /> {t.graph.legendOld} / {t.graph.legendFuture}
              </span>
            </span>
          </div>
        )}

        {/* 右上角 Obsidian 风格悬浮设置按钮与手风琴面板（默认收起，三组默认折叠关闭；实体详情展开时隐藏以免圆角边缘透出误触） */}
        <div
          ref={hudRef}
          className="graph-hud-tr"
          data-hidden={inspectorOpen}
          aria-hidden={inspectorOpen}
        >
          <button
            type="button"
            className="graph-settings-btn"
            aria-label={t.graph.displaySettings}
            aria-expanded={settingsOpen}
            aria-controls={settingsId}
            onClick={() => setSettingsOpen((value) => !value)}
          >
            <SlidersHorizontal size={16} />
            {hasActiveFilters && <span aria-hidden="true" className="graph-settings-dot" />}
          </button>

          <section
            ref={settingsPanelRef}
            id={settingsId}
            className="graph-settings-panel graph-glass"
            data-open={settingsOpen}
            aria-label={t.graph.displaySettings}
            aria-hidden={!settingsOpen}
          >
            {/* 筛选 */}
            <div className="graph-acc-group" data-open={openGroups.filters}>
              <button type="button" className="graph-acc-trigger" onClick={() => toggleGroup('filters')}>
                <span>{t.graph.filters}</span>
                <ChevronDown size={14} className="graph-acc-chev" />
              </button>
              <div className="graph-acc-body">
                <div className="graph-search-box">
                  <Search className="h-3.5 w-3.5 shrink-0 text-ghost" />
                  <input
                    ref={searchInput}
                    aria-label={t.graph.searchPlaceholder}
                    className="min-w-0 w-full bg-transparent text-base sm:text-[13px] text-foreground outline-none placeholder:text-ghost/65"
                    placeholder={t.graph.searchPlaceholder}
                    value={q}
                    onCompositionStart={() => setComposing(true)}
                    onCompositionEnd={() => setComposing(false)}
                    onChange={(e) => {
                      setQ(e.target.value)
                      setSelectedId(null)
                      setLocalMode(false)
                    }}
                  />
                  {q.length > 0 && (
                    <button
                      type="button"
                      aria-label={t.graph.clearSearch}
                      onClick={() => {
                        setQ('')
                        setComposing(false)
                        setSelectedId(null)
                        setLocalMode(false)
                        searchInput.current?.focus()
                      }}
                      className="grid h-[18px] w-[18px] shrink-0 place-items-center rounded-full text-ghost transition hover:bg-selected hover:text-foreground"
                    >
                      <X aria-hidden="true" className="h-3 w-3" />
                    </button>
                  )}
                </div>

                <fieldset className="flex flex-wrap gap-1.5">
                  <legend className="mb-2 w-full text-xs text-ghost">{t.graph.entityType}</legend>
                  {(Object.keys(t.graph.entityTypes) as EntityType[]).map(type => {
                    const checked = entityTypes.includes(type)
                    return (
                      <label key={type} className="graph-type-pill" data-active={checked}>
                        <input
                          type="checkbox"
                          className="sr-only"
                          checked={checked}
                          onChange={event => {
                            setEntityTypes(event.target.checked
                              ? [...entityTypes, type]
                              : entityTypes.filter(value => value !== type))
                            handleSelect(null)
                          }}
                        />
                        {t.graph.entityTypes[type]}
                      </label>
                    )
                  })}
                </fieldset>

                <div className="graph-ctrl-row">
                  <span>{t.graph.currentOnly}</span>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={liveOnly}
                    aria-label={t.graph.currentOnly}
                    onClick={() => setLiveOnly((value) => !value)}
                    className="graph-setting-switch"
                  >
                    <span aria-hidden="true" className="switch-track"><span className="switch-thumb" /></span>
                  </button>
                </div>

                <div className="graph-ctrl-row">
                  <span>{t.graph.hideSensitive}</span>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={hideSensitive}
                    aria-label={t.graph.hideSensitive}
                    onClick={() => {
                      setSelectedId(null)
                      setLocalMode(false)
                      setHideSensitive((value) => !value)
                    }}
                    className="graph-setting-switch"
                  >
                    <span aria-hidden="true" className="switch-track"><span className="switch-thumb" /></span>
                  </button>
                </div>
              </div>
            </div>

            {/* 显示 */}
            <div className="graph-acc-group" data-open={openGroups.display}>
              <button type="button" className="graph-acc-trigger" onClick={() => toggleGroup('display')}>
                <span>{t.graph.display}</span>
                <ChevronDown size={14} className="graph-acc-chev" />
              </button>
              <div className="graph-acc-body">
                <div className="graph-ctrl-row">
                  <span>{t.graph.showArrows}</span>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={settings.showArrows}
                    aria-label={t.graph.showArrows}
                    onClick={() => changeSetting('showArrows', !settings.showArrows)}
                    className="graph-setting-switch"
                  >
                    <span aria-hidden="true" className="switch-track"><span className="switch-thumb" /></span>
                  </button>
                </div>

                <div className="graph-ctrl-row">
                  <span>{t.graph.showRelations}</span>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={settings.showRelations}
                    aria-label={t.graph.showRelations}
                    onClick={() => changeSetting('showRelations', !settings.showRelations)}
                    className="graph-setting-switch"
                  >
                    <span aria-hidden="true" className="switch-track"><span className="switch-thumb" /></span>
                  </button>
                </div>

                <label className="graph-ctrl-row">
                  <span>{t.graph.labelVisibility}</span>
                  <span className="inline-flex shrink-0 items-center gap-2">
                    <input
                      className="range-slider w-[112px]"
                      type="range"
                      min="1"
                      max="6"
                      step="0.25"
                      value={settings.opacityScale}
                      style={sliderTrackStyle(settings.opacityScale, 1, 6)}
                      onChange={(event) => changeSetting('opacityScale', Number(event.target.value))}
                    />
                    <output className="w-9 text-right text-xs tabular-nums text-foreground/85">
                      {settings.opacityScale.toFixed(2).replace(/\.?0+$/, '')}
                    </output>
                  </span>
                </label>

                <label className="graph-ctrl-row">
                  <span>{t.graph.nodeSize}</span>
                  <span className="inline-flex shrink-0 items-center gap-2">
                    <input
                      className="range-slider w-[112px]"
                      type="range"
                      min="0.6"
                      max="1.8"
                      step="0.1"
                      value={settings.nodeScale}
                      style={sliderTrackStyle(settings.nodeScale, 0.6, 1.8)}
                      onChange={(event) => changeSetting('nodeScale', Number(event.target.value))}
                    />
                    <output className="w-9 text-right text-xs tabular-nums text-foreground/85">
                      {`${settings.nodeScale.toFixed(1)}×`}
                    </output>
                  </span>
                </label>

                <label className="graph-ctrl-row">
                  <span>{t.graph.lineThickness}</span>
                  <span className="inline-flex shrink-0 items-center gap-2">
                    <input
                      className="range-slider w-[112px]"
                      type="range"
                      min="0.4"
                      max="1.6"
                      step="0.1"
                      value={settings.lineWidth}
                      style={sliderTrackStyle(settings.lineWidth, 0.4, 1.6)}
                      onChange={(event) => changeSetting('lineWidth', Number(event.target.value))}
                    />
                    <output className="w-9 text-right text-xs tabular-nums text-foreground/85">
                      {`${settings.lineWidth.toFixed(1)}×`}
                    </output>
                  </span>
                </label>
              </div>
            </div>

            {/* 力导向 */}
            <div className="graph-acc-group" data-open={openGroups.forces}>
              <button type="button" className="graph-acc-trigger" onClick={() => toggleGroup('forces')}>
                <span>{t.graph.forces}</span>
                <ChevronDown size={14} className="graph-acc-chev" />
              </button>
              <div className="graph-acc-body">
                <label className="graph-ctrl-row">
                  <span>{t.graph.centerForce}</span>
                  <span className="inline-flex shrink-0 items-center gap-2">
                    <input
                      className="range-slider w-[112px]"
                      type="range"
                      min="0"
                      max="1"
                      step="0.05"
                      value={settings.centerForce}
                      style={sliderTrackStyle(settings.centerForce, 0, 1)}
                      onChange={(event) => changeSetting('centerForce', Number(event.target.value))}
                    />
                    <output className="w-9 text-right text-xs tabular-nums text-foreground/85">
                      {settings.centerForce.toFixed(2).replace(/\.?0+$/, '')}
                    </output>
                  </span>
                </label>

                <label className="graph-ctrl-row">
                  <span>{t.graph.repulsion}</span>
                  <span className="inline-flex shrink-0 items-center gap-2">
                    <input
                      className="range-slider w-[112px]"
                      type="range"
                      min="0.1"
                      max="2.5"
                      step="0.1"
                      value={settings.repelForce}
                      style={sliderTrackStyle(settings.repelForce, 0.1, 2.5)}
                      onChange={(event) => changeSetting('repelForce', Number(event.target.value))}
                    />
                    <output className="w-9 text-right text-xs tabular-nums text-foreground/85">
                      {settings.repelForce.toFixed(1)}
                    </output>
                  </span>
                </label>

                <label className="graph-ctrl-row">
                  <span>{t.graph.linkForce}</span>
                  <span className="inline-flex shrink-0 items-center gap-2">
                    <input
                      className="range-slider w-[112px]"
                      type="range"
                      min="0.1"
                      max="1"
                      step="0.05"
                      value={settings.linkForce}
                      style={sliderTrackStyle(settings.linkForce, 0.1, 1)}
                      onChange={(event) => changeSetting('linkForce', Number(event.target.value))}
                    />
                    <output className="w-9 text-right text-xs tabular-nums text-foreground/85">
                      {settings.linkForce.toFixed(2).replace(/\.?0+$/, '')}
                    </output>
                  </span>
                </label>

                <label className="graph-ctrl-row">
                  <span>{t.graph.linkDistance}</span>
                  <span className="inline-flex shrink-0 items-center gap-2">
                    <input
                      className="range-slider w-[112px]"
                      type="range"
                      min="10"
                      max="160"
                      step="5"
                      value={settings.linkDistance}
                      style={sliderTrackStyle(settings.linkDistance, 10, 160)}
                      onChange={(event) => changeSetting('linkDistance', Number(event.target.value))}
                    />
                    <output className="w-9 text-right text-xs tabular-nums text-foreground/85">
                      {settings.linkDistance}
                    </output>
                  </span>
                </label>

                <button type="button" className="graph-reset-link" onClick={resetGraph}>
                  {t.graph.resetView}
                </button>
              </div>
            </div>
          </section>
        </div>

        {/* WebGL 力导向画布 */}
        <ForceGraph
          data={displayData}
          dataScope={JSON.stringify([searchQuery, [...entityTypes].sort(), hideSensitive, activeLocal ? selected?.id : 'global'])}
          liveOnly={liveOnly}
          keepIsolatedUser={keepDisplayIsolatedUser}
          selectedId={selected?.id ?? null}
          showLoading={Boolean(settled && hasGraph)}
          onSelect={handleSelect}
          actionsRef={actionsRef}
        />

        {pending && !hasGraph && (
          <div className="pointer-events-none absolute inset-0 grid place-items-center"><Spinner /></div>
        )}
        {isError && (
          <div className="absolute inset-x-4 top-16 z-20 mx-auto max-w-md">
            <ErrorState message={(error as Error).message} onRetry={() => void refetch()} />
          </div>
        )}
        {settled && !hasGraph && !data.has_more && (
          <div className="graph-empty-state" role="status">
            <EmptyState title={filteredEmpty ? t.graph.noResultsTitle : t.graph.emptyTitle} />
          </div>
        )}

        {/* 按需滑出的 Apple 极简毛玻璃实体详情浮层 */}
        <aside
          className="graph-inspector graph-glass"
          data-open={inspectorOpen}
          aria-label={t.graph.entityInfo}
          aria-hidden={!inspectorOpen}
        >
          {selected && (
            <>
              <div className="graph-insp-head">
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0 break-words text-[16px] font-semibold leading-snug tracking-[-0.015em] text-foreground">
                    {selected.name}
                  </div>
                  <button
                    type="button"
                    aria-label={t.graph.closeDetails}
                    className="graph-tool shrink-0"
                    onClick={() => handleSelect(null)}
                  >
                    <X size={15} />
                  </button>
                </div>
                <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-0.5 text-[11.5px] tabular-nums text-ghost">
                  <span className="font-medium">
                    {t.graph.entityTypes[selected.type]} · {t.graph.edgeCount(related.length)}
                  </span>
                  <span>
                    {t.graph.createdAt} {formatDate(selected.createdAt)}
                  </span>
                </div>
              </div>

              <div className="graph-insp-toolbar">
                <button
                  type="button"
                  className="graph-seg-btn"
                  data-active={activeLocal}
                  onClick={() => setLocalMode((value) => !value)}
                >
                  {activeLocal ? t.graph.exitLocalGraph : t.graph.localGraph}
                </button>
                <button
                  type="button"
                  className="graph-seg-btn"
                  onClick={() => actionsRef.current?.centerOn(selected.id)}
                >
                  {t.graph.centerNode}
                </button>
              </div>

              <div className="graph-insp-body">
                <ul className="flex flex-col gap-2">
                  {(showAllRelations ? related : related.slice(0, INSPECTOR_INITIAL_RELATIONS)).map((e, i) => {
                    const sourceName = names.get(e.source) ?? e.source
                    const targetName = names.get(e.target) ?? e.target
                    const factText = e.fact_text?.trim()
                    const repeatsRelation = factText?.replace(/\s+/g, ' ') === `${sourceName} ${e.predicate} ${targetName}`
                    const isHistory = e.status === 'history'
                    return (
                      <li key={`${e.fact_id ?? i}`} className="graph-rel-item">
                        <div className={`break-words text-xs leading-relaxed text-foreground${isHistory ? ' line-through opacity-60' : ''}`}>
                          {e.source === selected.id ? (
                            <strong className="font-semibold text-foreground">{sourceName}</strong>
                          ) : (
                            <button type="button" className="graph-rel-jump" onClick={() => jumpToEntity(e.source)}>
                              {sourceName}
                            </button>
                          )}
                          {' '}
                          <span className="graph-rel-pred">{e.predicate}</span>
                          {' '}
                          {e.target === selected.id ? (
                            <strong className="font-semibold text-foreground">{targetName}</strong>
                          ) : (
                            <button type="button" className="graph-rel-jump" onClick={() => jumpToEntity(e.target)}>
                              {targetName}
                            </button>
                          )}
                        </div>
                        {factText && !repeatsRelation && (
                          <div className={`mt-1.5 break-words text-xs leading-relaxed text-ghost${isHistory ? ' line-through opacity-60' : ''}`}>
                            {factText}
                          </div>
                        )}
                        <div className="mt-1.5 text-right text-[11px] tabular-nums text-ghost/75">
                          {splitStamp(e.valid_at_h).date}
                          {e.status === 'future' && ` · ${t.graph.legendFuture}`}
                          {e.status === 'history' && ` · ${t.graph.legendOld}${e.invalid_at_h ? ` ${splitStamp(e.invalid_at_h).date}` : ''}`}
                        </div>
                      </li>
                    )
                  })}
                </ul>
                {related.length > INSPECTOR_INITIAL_RELATIONS && (
                  <button
                    type="button"
                    className="graph-seg-btn mt-1 w-full shrink-0"
                    onClick={() => setShowAllRelations((value) => !value)}
                  >
                    {showAllRelations
                      ? t.common.showLess
                      : t.graph.showAllRelations(related.length - INSPECTOR_INITIAL_RELATIONS)}
                  </button>
                )}
              </div>
            </>
          )}
        </aside>
      </section>
    </div>
  )
}
