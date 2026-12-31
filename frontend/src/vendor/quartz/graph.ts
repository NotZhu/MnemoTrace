/*
 * Adapted from Quartz graph.inline.ts, MIT License, Copyright (c) 2021 jackyzha0.
 * Upstream: d25a6eabf96751ffca56f8a8139272def7a65041.
 * See ../../../vendor/quartz/LICENSE.txt and README.md for provenance and changes.
 */
import { drag, dragEnable, select, zoom, zoomIdentity } from 'd3'
import type { D3DragEvent, ZoomTransform } from 'd3'
import { Application, Circle, Container, Graphics, Text } from 'pixi.js'
// 服务端 CSP 禁止动态 Function；使用 Pixi 的静态 shader/uniform 同步实现。
import 'pixi.js/unsafe-eval'
import { Group as TweenGroup, Tween } from '@tweenjs/tween.js'
import type { GraphData } from '../../types'
import { configureQuartzForces, createQuartzModel, createQuartzSimulation } from './model'
import type { QuartzLink, QuartzNode } from './model'
import { DEFAULT_QUARTZ_SETTINGS } from './types'
import type { QuartzGraphController, QuartzGraphSettings, QuartzGraphView, QuartzGraphViewCache } from './types'
import { graphViewSignature } from './view'
import { visibleGraph } from '../../lib/graphVisibility'
import { applyEntrance, prepareEntrance } from './motion'
import type { QuartzEntrance } from './motion'
import {
  computeMinimapLayout,
  minimapToWorld,
  worldToMinimap,
  type MinimapLayout,
} from './minimap'

interface NodeRenderData {
  node: QuartzNode; gfx: Graphics; label: Text
  overviewName: string; overviewWidth: number
  alpha: number; labelAlpha: number
  drawnRadius: number; drawnColor: string; hitRadius: number
  drawnSelected: boolean; drawnRingGap: number; drawnRingWidth: number
}
interface LinkRenderData { link: QuartzLink; gfx: Graphics; label: Text; alpha: number }

export async function createQuartzGraph(host: HTMLElement, data: GraphData, options: {
  settings: QuartzGraphSettings
  selectedId: string | null
  onSelect(id: string | null): void
  signal: AbortSignal
  liveOnly?: boolean
  keepIsolatedUser?: boolean
  viewCache?: QuartzGraphViewCache
  minimapCanvas?: HTMLCanvasElement | null
}): Promise<QuartzGraphController> {
  let size = { width: Math.max(1, host.clientWidth), height: Math.max(1, host.clientHeight) }
  let settings = { ...options.settings }, currentData = data
  let liveOnly = options.liveOnly ?? false
  let keepIsolatedUser = options.keepIsolatedUser ?? true
  let visibleNodeIds = new Set(visibleGraph(data, liveOnly, keepIsolatedUser).nodes.map(node => node.id))
  let liveNodeIds = new Set<string>()
  let selectedId = options.selectedId, hoveredId: string | null = null, focusId: string | null = null
  let disposed = false, dragging = false, panning = false
  let mounted = false
  let hasLayout = false
  let frame: number | null = null
  let transform = zoomIdentity
  let smoothCamera: { k: number; x: number; y: number } | null = null
  let lastRenderTime = 0
  let geometryVersion = 0
  let lastLinkKey = ''
  let minimapCacheKey = ''
  let minimapBuffer: HTMLCanvasElement | null = null
  const preference = window.matchMedia('(prefers-reduced-motion: reduce)')
  const tweens = new TweenGroup()
  let entrancePositions: QuartzGraphView['nodes'] | null = null
  let playback: { entrance: QuartzEntrance; startedAt: number } | null = null
  const app = new Application()
  try {
    await app.init({ width: size.width, height: size.height, antialias: true, autoStart: false, autoDensity: true,
      backgroundAlpha: 0, preference: 'webgl', resolution: Math.min(window.devicePixelRatio || 1, 2), eventMode: 'static' })
  } catch (error) {
    if (app.renderer) app.destroy(true, { children: true })
    throw error
  }
  if (options.signal.aborted) { app.destroy(true, { children: true }); throw new DOMException('Cancelled', 'AbortError') }
  const canvas = app.canvas
  canvas.setAttribute('aria-hidden', 'true')
  host.appendChild(canvas)
  const stage = app.stage
  const linkContainer = new Container({ zIndex: 1, isRenderGroup: true })
  const nodesContainer = new Container({ zIndex: 2, isRenderGroup: true })
  const labelsContainer = new Container({ zIndex: 3, isRenderGroup: true })
  labelsContainer.sortableChildren = true
  stage.sortableChildren = true
  stage.addChild(linkContainer, nodesContainer, labelsContainer)
  const nodeRenderData: NodeRenderData[] = [], linkRenderData: LinkRenderData[] = []
  const minimapCanvas = options.minimapCanvas ?? null
  let minimapLayout: MinimapLayout | null = null
  let minimapDragging = false
  let model = createQuartzModel(data)
  const simulation = createQuartzSimulation(model, settings)
  const surface = select<HTMLCanvasElement, unknown>(canvas)

  function readPalette() {
    const style = getComputedStyle(host)
    const color = (name: string, fallback: string) => {
      const value = style.getPropertyValue(name).trim()
      return value ? `rgb(${value.split(/\s+/).join(',')})` : fallback
    }
    return { node: color('--graph-node', '#9baeca'), nodeMuted: color('--graph-node-muted', '#64748b'),
      link: color('--graph-link', '#718096'),
      text: color('--graph-text', '#9baeca'), active: color('--graph-active', '#c3d4eb'),
      foreground: color('--memory-text', '#edf3fa'), fontFamily: style.fontFamily }
  }
  let palette = readPalette()

  function syncCursor() {
    if (dragging || panning) canvas.style.cursor = 'grabbing'
    else if (hoveredId) canvas.style.cursor = 'pointer'
    else canvas.style.cursor = ''
  }

  function requestRender() {
    if (!disposed && frame === null) frame = requestAnimationFrame(render)
  }

  function renderMinimap(focusNodeId: string | null) {
    if (!minimapCanvas) return
    const ctx = minimapCanvas.getContext('2d')
    if (!ctx) return
    const cssWidth = minimapCanvas.clientWidth || 152
    const cssHeight = minimapCanvas.clientHeight || 100
    const dpr = Math.min(window.devicePixelRatio || 1, 2)
    const pixelW = Math.max(1, Math.round(cssWidth * dpr))
    const pixelH = Math.max(1, Math.round(cssHeight * dpr))
    if (minimapCanvas.width !== pixelW || minimapCanvas.height !== pixelH) {
      minimapCanvas.width = pixelW
      minimapCanvas.height = pixelH
      minimapCacheKey = ''
    }

    const nextCacheKey = `${geometryVersion}|${pixelW}x${pixelH}|${focusNodeId ?? ''}|${selectedId ?? ''}|${liveOnly}|${palette.link}|${palette.node}|${palette.active}`
    const canCache = typeof document.createElement === 'function'
    if (canCache) {
      if (!minimapBuffer) minimapBuffer = document.createElement('canvas')
      if (minimapBuffer.width !== pixelW || minimapBuffer.height !== pixelH) {
        minimapBuffer.width = pixelW
        minimapBuffer.height = pixelH
        minimapCacheKey = ''
      }
    }

    if (minimapCacheKey !== nextCacheKey || !canCache) {
      minimapCacheKey = nextCacheKey
      minimapLayout = computeMinimapLayout(model.nodes, visibleNodeIds, cssWidth, cssHeight, 10)
      const baseCtx = canCache ? minimapBuffer!.getContext('2d') : ctx
      if (baseCtx) {
        baseCtx.save()
        baseCtx.setTransform(dpr, 0, 0, dpr, 0, 0)
        baseCtx.clearRect(0, 0, cssWidth, cssHeight)
        if (minimapLayout) {
          baseCtx.strokeStyle = palette.link
          baseCtx.lineWidth = 0.8
          baseCtx.globalAlpha = 0.28
          baseCtx.beginPath()
          for (const { link } of linkRenderData) {
            if (liveOnly && !link.record.live) continue
            if (!visibleNodeIds.has(link.source.id) || !visibleNodeIds.has(link.target.id)) continue
            const a = worldToMinimap(link.source.x ?? 0, link.source.y ?? 0, minimapLayout)
            const b = worldToMinimap(link.target.x ?? 0, link.target.y ?? 0, minimapLayout)
            baseCtx.moveTo(a.x, a.y)
            baseCtx.lineTo(b.x, b.y)
          }
          baseCtx.stroke()

          for (const { node } of nodeRenderData) {
            if (!visibleNodeIds.has(node.id)) continue
            const pt = worldToMinimap(node.x ?? 0, node.y ?? 0, minimapLayout)
            const isFocused = node.id === focusNodeId || node.id === selectedId
            baseCtx.globalAlpha = isFocused ? 1 : liveNodeIds.has(node.id) ? 0.85 : 0.45
            baseCtx.fillStyle = isFocused ? palette.active : palette.node
            baseCtx.beginPath()
            baseCtx.arc(pt.x, pt.y, isFocused ? 2.8 : 1.7, 0, Math.PI * 2)
            baseCtx.fill()
          }
        }
        baseCtx.restore()
      }
    }

    ctx.save()
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
    if (canCache) {
      ctx.clearRect(0, 0, cssWidth, cssHeight)
      if (!minimapLayout) {
        ctx.restore()
        return
      }
      ctx.drawImage(minimapBuffer!, 0, 0, cssWidth, cssHeight)
    } else if (!minimapLayout) {
      ctx.restore()
      return
    }

    // 投影当前主视口矩形到小地图坐标系。
    const leftLocal = -transform.x / transform.k - size.width / 2
    const topLocal = -transform.y / transform.k - size.height / 2
    const rightLocal = (size.width - transform.x) / transform.k - size.width / 2
    const bottomLocal = (size.height - transform.y) / transform.k - size.height / 2
    const tl = worldToMinimap(leftLocal, topLocal, minimapLayout)
    const br = worldToMinimap(rightLocal, bottomLocal, minimapLayout)
    const rx = Math.max(1, Math.min(cssWidth - 2, tl.x))
    const ry = Math.max(1, Math.min(cssHeight - 2, tl.y))
    const rw = Math.max(8, Math.min(cssWidth - rx - 1, br.x - rx))
    const rh = Math.max(6, Math.min(cssHeight - ry - 1, br.y - ry))

    ctx.globalAlpha = 0.14
    ctx.fillStyle = palette.active
    ctx.fillRect(rx, ry, rw, rh)
    ctx.globalAlpha = 0.72
    ctx.strokeStyle = palette.active
    ctx.lineWidth = 1.1
    ctx.strokeRect(rx, ry, rw, rh)
    ctx.restore()
  }

  function activeInfo() {
    const candidate = hoveredId ?? focusId ?? selectedId
    const id = candidate && visibleNodeIds.has(candidate) ? candidate : null
    const neighbors = new Set<string>(id ? [id] : [])
    if (id) for (const { source, target, record } of model.links) {
      if (liveOnly && !record.live) continue
      if (source.id === id || target.id === id) { neighbors.add(source.id); neighbors.add(target.id) }
    }
    return { id, neighbors }
  }

  const MIN_ZOOM = 0.15
  const MAX_ZOOM = 6
  const EXPAND_NAME_ZOOM = 1.65

  function visualRadius(node: QuartzNode, focused = false) {
    const base = node.radius * settings.nodeScale
    // 缩远时保留最小可视半径，放大时平缓增长，贴近 Obsidian 的圆点比例。
    const compensated = transform.k < 1
      ? Math.max(base * Math.pow(transform.k, -0.35), 2.2 / transform.k)
      : base * Math.pow(transform.k, -0.25)
    return focused ? compensated * 1.12 : compensated
  }

  function syncNodeLabelText(item: NodeRenderData, active: boolean) {
    const text = active || transform.k >= EXPAND_NAME_ZOOM ? item.node.name : item.overviewName
    if (item.label.text !== text) item.label.text = text
  }

  function computeLabelAlpha(item: NodeRenderData, id: string | null, neighbors: Set<string>) {
    const active = item.node.id === id, neighbor = !!id && neighbors.has(item.node.id)
    // 与 Obsidian 一致：textFadeThreshold 越大，文字越早淡出（需放得更大才显现）；缩远时仅显示当前聚焦节点名。
    const baseOpacity = Math.max(0, Math.min(0.84, (Math.log2(transform.k) + 0.78 - settings.textFadeThreshold * 0.5) / 1.05))
    const mutedScale = liveNodeIds.has(item.node.id) ? 1 : 0.72
    if (active) return 1
    if (neighbor) return Math.min(0.92, baseOpacity * 1.15)
    return id ? baseOpacity * 0.08 : baseOpacity * mutedScale
  }

  function syncZoomLabels() {
    const { id, neighbors } = activeInfo()
    for (const item of nodeRenderData) {
      item.labelAlpha = computeLabelAlpha(item, id, neighbors)
      syncNodeLabelText(item, item.node.id === id)
    }
    requestRender()
  }

  function updateAppearance() {
    tweens.removeAll()
    const { id, neighbors } = activeInfo()
    for (const item of nodeRenderData) {
      const active = item.node.id === id, neighbor = !!id && neighbors.has(item.node.id)
      const alpha = !id || active ? 1 : neighbor ? 0.92 : 0.12
      const labelAlpha = computeLabelAlpha(item, id, neighbors)
      syncNodeLabelText(item, active)
      item.label.zIndex = active ? 2 : neighbor ? 1 : 0
      if (preference.matches) { item.alpha = alpha; item.labelAlpha = labelAlpha }
      else new Tween(item, tweens).to({ alpha, labelAlpha }, 180).start()
    }
    for (const item of linkRenderData) {
      const connected = item.link.source.id === id || item.link.target.id === id
      const alpha = !id ? 0.26 : connected ? 0.92 : 0.06
      if (preference.matches) item.alpha = alpha
      else new Tween(item, tweens).to({ alpha }, 180).start()
    }
    requestRender()
  }

  function dashedLine(gfx: Graphics, ax: number, ay: number, bx: number, by: number) {
    const distance = Math.hypot(bx - ax, by - ay)
    if (!distance) return
    // 放大时限制单条虚线的分段上限，避免长边被切出数百段触发每帧重建卡顿。
    const step = Math.max(9 / transform.k, distance / 48)
    const dash = step * (4 / 9)
    for (let d = 0; d < distance; d += step) {
      const end = Math.min(distance, d + dash)
      gfx.moveTo(ax + (bx - ax) * d / distance, ay + (by - ay) * d / distance)
        .lineTo(ax + (bx - ax) * end / distance, ay + (by - ay) * end / distance)
    }
  }

  function render(time: number) {
    frame = null
    if (disposed) return
    const dt = lastRenderTime > 0 ? Math.min(0.05, Math.max(0.004, (time - lastRenderTime) / 1000)) : 1 / 60
    lastRenderTime = time
    if (smoothCamera) {
      const ease = preference.matches ? 1 : 1 - Math.exp(-22 * dt)
      const nk = transform.k + (smoothCamera.k - transform.k) * ease
      const nx = transform.x + (smoothCamera.x - transform.x) * ease
      const ny = transform.y + (smoothCamera.y - transform.y) * ease
      const done = Math.abs(smoothCamera.k - nk) < 0.001 && Math.abs(smoothCamera.x - nx) < 0.3 && Math.abs(smoothCamera.y - ny) < 0.3
      const nextTransform = done
        ? zoomIdentity.translate(smoothCamera.x, smoothCamera.y).scale(smoothCamera.k)
        : zoomIdentity.translate(nx, ny).scale(nk)
      if (done) smoothCamera = null
      transform = nextTransform
      stage.scale.set(nextTransform.k); stage.position.set(nextTransform.x, nextTransform.y)
      ;(canvas as HTMLCanvasElement & { __zoom?: ZoomTransform }).__zoom = nextTransform
      const { id: focusTarget, neighbors: focusNeighbors } = activeInfo()
      for (const item of nodeRenderData) {
        item.labelAlpha = computeLabelAlpha(item, focusTarget, focusNeighbors)
        syncNodeLabelText(item, item.node.id === focusTarget)
      }
    }
    if (playback) {
      geometryVersion++
      if (applyEntrance(model.nodes, playback.entrance, time - playback.startedAt)) {
        playback = null; entrancePositions = null
      }
    }
    const hadTweens = tweens.getAll().length > 0
    tweens.update(time, false)
    const { id, neighbors } = activeInfo()
    for (const item of nodeRenderData) {
      const { node, gfx, label } = item
      gfx.visible = label.visible = visibleNodeIds.has(node.id)
      if (!gfx.visible) continue
      const x = (node.x ?? 0) + size.width / 2, y = (node.y ?? 0) + size.height / 2
      const isSelected = node.id === selectedId
      const active = node.id === id || isSelected
      const isLive = liveNodeIds.has(node.id)
      const drawRadius = visualRadius(node, node.id === id)
      const nodeColor = active ? palette.active : isLive ? palette.node : palette.nodeMuted
      // 仅选中态绘制外圈细圆环，间距与线宽按缩放反比保持屏幕等宽。
      const ringGap = isSelected ? 3 / transform.k : 0
      const ringWidth = isSelected ? 1.6 / transform.k : 0
      if (
        Math.abs(item.drawnRadius - drawRadius) > 0.01
        || item.drawnColor !== nodeColor
        || item.drawnSelected !== isSelected
        || (isSelected && (Math.abs(item.drawnRingGap - ringGap) > 0.01 || Math.abs(item.drawnRingWidth - ringWidth) > 0.01))
      ) {
        gfx.clear()
        gfx.circle(0, 0, drawRadius).fill({ color: nodeColor })
        if (isSelected) {
          gfx.circle(0, 0, drawRadius + ringGap).stroke({ width: ringWidth, color: palette.active, alpha: 0.9 })
        }
        item.drawnRadius = drawRadius
        item.drawnColor = nodeColor
        item.drawnSelected = isSelected
        item.drawnRingGap = ringGap
        item.drawnRingWidth = ringWidth
      }
      gfx.position.set(x, y); gfx.alpha = item.alpha
      const hitRadius = Math.max(drawRadius, 10 / transform.k)
      if (Math.abs(item.hitRadius - hitRadius) > 0.01) {
        gfx.hitArea = new Circle(0, 0, hitRadius)
        item.hitRadius = hitRadius
      }
      const fontScale = transform.k < 1
        ? 0.85 + 0.15 * Math.max(0, transform.k)
        : 1 + Math.min(0.12, (transform.k - 1) * 0.04)
      label.position.set(x, y + drawRadius + (isSelected ? 7.5 : 4.5) / transform.k)
      label.scale.set(((node.id === id ? 1.08 : 1) * fontScale) / transform.k)
      label.alpha = item.labelAlpha
      const nextNodeFill = id && neighbors.has(node.id) ? palette.foreground : palette.text
      if (label.style.fill !== nextNodeFill) label.style.fill = nextNodeFill
    }
    // 纯平移时连线几何与缩放无关，跳过全量 Graphics 重建以保持高帧率。
    const nextLinkKey = hadTweens
      ? ''
      : `${geometryVersion}|${transform.k}|${id ?? ''}|${selectedId ?? ''}|${liveOnly}|${settings.lineWidth}|${settings.nodeScale}|${settings.showArrows}|${settings.showRelations}|${palette.active}|${palette.link}|${palette.text}`
    if (!nextLinkKey || nextLinkKey !== lastLinkKey) {
      lastLinkKey = nextLinkKey
      // 同一对实体的多条可见边合并为单线绘制，关系标签按行纵向错排防重叠（超过 3 条折叠为 +N）。
      const pairGroups = new Map<string, LinkRenderData[]>()
      for (const item of linkRenderData) {
        const { link, gfx, label } = item
        gfx.visible = !liveOnly || link.record.live
        if (!gfx.visible) { label.visible = false; continue }
        const a = link.source.id, b = link.target.id
        const pairKey = a < b ? `${a}\0${b}` : `${b}\0${a}`
        let group = pairGroups.get(pairKey)
        if (!group) { group = []; pairGroups.set(pairKey, group) }
        group.push(item)
      }

      for (const group of pairGroups.values()) {
        const primary = group.find((entry) => entry.link.record.live) ?? group[0]!
        const drawnDirections = new Set<string>()
        const labelSlots: Array<{ item: LinkRenderData; text: string; alpha: number; active: boolean }> = []
        const seenPredicates = new Set<string>()

        for (const item of group) {
          const { link, gfx, label } = item
          const active = id === link.source.id || id === link.target.id
          const ax = (link.source.x ?? 0) + size.width / 2, ay = (link.source.y ?? 0) + size.height / 2
          const bx = (link.target.x ?? 0) + size.width / 2, by = (link.target.y ?? 0) + size.height / 2
          const worldDist = Math.hypot(bx - ax, by - ay)
          const strokeColor = active ? palette.active : palette.link
          gfx.clear()

          if (item === primary) {
            if (link.source === link.target) gfx.circle(ax, ay - 17, 17)
            else if (link.record.live) gfx.moveTo(ax, ay).lineTo(bx, by)
            else dashedLine(gfx, ax, ay, bx, by)
            gfx.stroke({ width: settings.lineWidth * (active ? 1.45 : 0.9) / transform.k,
              color: strokeColor, alpha: Math.min(1, item.alpha * (link.record.live ? 1 : 1.25)) })
          }

          const dirKey = `${link.source.id}\0${link.target.id}`
          if (settings.showArrows && link.source !== link.target && item.alpha > 0.18 && !drawnDirections.has(dirKey)) {
            drawnDirections.add(dirKey)
            const dx = bx - ax, dy = by - ay
            const targetRadius = visualRadius(link.target, link.target.id === id) + 3.5 / transform.k
            if (worldDist > targetRadius + 8 / transform.k) {
              const ux = dx / worldDist, uy = dy / worldDist
              const tipX = bx - ux * targetRadius, tipY = by - uy * targetRadius
              const arrowSize = (active ? 5.5 : 4.2) / transform.k
              gfx.moveTo(tipX, tipY)
                .lineTo(tipX - ux * arrowSize - uy * arrowSize * 0.55, tipY - uy * arrowSize + ux * arrowSize * 0.55)
                .lineTo(tipX - ux * arrowSize + uy * arrowSize * 0.55, tipY - uy * arrowSize - ux * arrowSize * 0.55)
                .closePath()
                .fill({ color: strokeColor, alpha: Math.min(1, item.alpha * 1.15) })
            }
          }

          // 关闭关系标签时彻底隐藏；开启后按缩放比例与边长平滑淡入（总览不挤作一团，放大后一并显现）。
          label.visible = false
          if (settings.showRelations) {
            const screenDist = link.source === link.target ? 120 : worldDist * transform.k
            const spaceFade = Math.max(0, Math.min(1, (screenDist - 68) / 47))
            let relFade = 0
            if (active) {
              relFade = Math.max(0, Math.min(0.95, (transform.k - 0.65) / 0.45)) * spaceFade
            } else if (!id) {
              relFade = Math.max(0, Math.min(0.8, (transform.k - 1.25) / 0.6)) * spaceFade
            }
            const labelAlpha = relFade * (active ? 1 : Math.min(1, item.alpha * 2.2))
            if (labelAlpha > 0.03 && !seenPredicates.has(link.record.predicate)) {
              seenPredicates.add(link.record.predicate)
              labelSlots.push({ item, text: link.record.predicate, alpha: labelAlpha, active })
            }
          }
        }

        if (!labelSlots.length) continue
        const refLink = primary.link
        const ax = (refLink.source.x ?? 0) + size.width / 2, ay = (refLink.source.y ?? 0) + size.height / 2
        const bx = (refLink.target.x ?? 0) + size.width / 2, by = (refLink.target.y ?? 0) + size.height / 2
        const midX = refLink.source === refLink.target ? ax : (ax + bx) / 2
        const midY = refLink.source === refLink.target ? ay - 36 : (ay + by) / 2
        const total = labelSlots.length
        const visibleCount = total > 3 ? 3 : total
        const lineStep = 15 / transform.k

        for (let i = 0; i < visibleCount; i++) {
          const slot = labelSlots[i]!
          const label = slot.item.label
          const text = total > 3 && i === 2 ? `+${total - 2}` : slot.text
          if (label.text !== text) label.text = text
          label.visible = true
          const y = visibleCount === 1
            ? (refLink.source === refLink.target ? midY : midY - 6 / transform.k)
            : midY + (i - (visibleCount - 1) / 2) * lineStep + 5.5 / transform.k
          label.position.set(midX, y)
          label.scale.set(1 / transform.k)
          label.alpha = slot.alpha
          const nextLinkFill = slot.active ? palette.active : palette.text
          if (label.style.fill !== nextLinkFill) label.style.fill = nextLinkFill
        }
      }
    }
    app.renderer.render(stage)
    renderMinimap(id)
    if (smoothCamera || playback || tweens.getAll().length) requestRender()
    else lastRenderTime = 0
  }

  function makeLabel(text: string, fontSize: number, anchorY = 1) {
    return new Text({ text, eventMode: 'none', anchor: { x: 0.5, y: anchorY },
      style: { fontSize, fontFamily: palette.fontFamily, fill: palette.text },
      resolution: Math.min((window.devicePixelRatio || 1) * 1.5, 3) })
  }

  function compactLabel(label: Text) {
    const characters = Array.from(label.text)
    if (label.getLocalBounds().width <= 120) return label.text
    let low = 0, high = characters.length
    while (low < high) {
      const middle = Math.ceil((low + high) / 2)
      label.text = characters.slice(0, middle).join('') + '…'
      if (label.getLocalBounds().width <= 120) low = middle
      else high = middle - 1
    }
    label.text = characters.slice(0, low).join('') + '…'
    return label.text
  }

  function saveView(visiblePositions = false) {
    if (!mounted || !options.viewCache) return
    options.viewCache.set({ signature: graphViewSignature(currentData, settings),
      nodes: (!visiblePositions && entrancePositions) || model.nodes.map(node => ({ id: node.id, x: node.x ?? 0, y: node.y ?? 0 })),
      width: size.width, height: size.height, transform: { k: transform.k, x: transform.x, y: transform.y } })
  }

  function startEntrance() {
    if (preference.matches || model.nodes.length < 2) return
    // 首次与切页返回共用自然受力入场，相机保持不动。
    // 入场中离开仍保存收拢前的基准，避免快速切页反复压缩布局。
    entrancePositions = model.nodes.map(node => ({ id: node.id, x: node.x ?? 0, y: node.y ?? 0 }))
    for (const node of model.nodes) {
      node.x = (node.x ?? 0) * 0.88; node.y = (node.y ?? 0) * 0.88
      node.vx = 0; node.vy = 0
    }
    simulation.alphaTarget(0).alpha(0.35).restart()
  }

  function stopEntrance() {
    playback = null
    entrancePositions = null
  }

  function cancelPlayback() {
    stopEntrance()
    smoothCamera = null
  }

  function mountModel(next: GraphData, {
    preservePositions = true, restoreView = true, planEntrance = false, preserveView = false,
  } = {}) {
    preserveView = preserveView && hasLayout
    const previousIds = new Set(preservePositions ? model.nodes.map(node => node.id) : [])
    const saved = restoreView ? options.viewCache?.get(graphViewSignature(next, settings)) : undefined
    mounted = false
    playback = null
    simulation.stop()
    tweens.removeAll()
    entrancePositions = null
    for (const container of [linkContainer, nodesContainer, labelsContainer]) {
      for (const child of container.removeChildren()) child.destroy({ children: true })
    }
    nodeRenderData.length = 0; linkRenderData.length = 0
    model = createQuartzModel(next, preservePositions ? model.nodes : [])
    hasLayout = preserveView ? hasLayout : model.nodes.length > 0
    // 已显示节点优先使用当前位置；重新出现的节点复用该结果的有界视图缓存。
    const restoredIds = new Set<string>()
    if (preserveView && saved) {
      const positions = new Map(saved.nodes.map(node => [node.id, node]))
      for (const node of model.nodes) {
        const position = positions.get(node.id)
        if (!previousIds.has(node.id) && position && Number.isFinite(position.x) && Number.isFinite(position.y)) {
          node.x = position.x; node.y = position.y
          restoredIds.add(node.id)
        }
      }
    }
    visibleNodeIds = new Set(visibleGraph(next, liveOnly, keepIsolatedUser).nodes.map(node => node.id))
    liveNodeIds = new Set<string>()
    for (const edge of next.edges) {
      if (edge.live) { liveNodeIds.add(edge.source); liveNodeIds.add(edge.target) }
    }
    simulation.nodes(model.nodes)
    configureQuartzForces(simulation, model, settings)
    hoveredId = null; focusId = null; canvas.title = ''; syncCursor()
    geometryVersion++
    lastLinkKey = ''
    for (const node of model.nodes) {
      const gfx = new Graphics({ eventMode: 'static', label: node.id, hitArea: new Circle(0, 0, 12) })
      const label = makeLabel(node.name, 12, 0)
      const overviewName = compactLabel(label), overviewWidth = label.getLocalBounds().width
      gfx.on('pointerover', () => { if (!dragging && !panning) { hoveredId = node.id; syncCursor(); updateAppearance() } })
      gfx.on('pointerleave', () => { if (!dragging && !panning) { hoveredId = null; syncCursor(); updateAppearance() } })
      nodesContainer.addChild(gfx); labelsContainer.addChild(label)
      nodeRenderData.push({
        node, gfx, label, overviewName, overviewWidth, alpha: 1, labelAlpha: 1,
        drawnRadius: -1, drawnColor: '', hitRadius: 12,
        drawnSelected: false, drawnRingGap: 0, drawnRingWidth: 0,
      })
    }
    for (const link of model.links) {
      const gfx = new Graphics({ eventMode: 'none' }), label = makeLabel(link.record.predicate, 11)
      linkContainer.addChild(gfx); labelsContainer.addChild(label)
      linkRenderData.push({ link, gfx, label, alpha: 1 })
    }
    if (preserveView) {
      const known = model.nodes.filter(node => previousIds.has(node.id) || restoredIds.has(node.id))
      if (known.length < model.nodes.length) {
        // 仅为新节点求位置；临时固定已有节点，避免过滤导致整图跳动。
        for (const node of known) { node.fx = node.x; node.fy = node.y }
        const ticks = Math.ceil(Math.log(simulation.alphaMin()) / Math.log(1 - simulation.alphaDecay()))
        simulation.alphaTarget(0).alpha(1).tick(ticks)
        for (const node of known) { delete node.fx; delete node.fy }
      }
      for (const node of model.nodes) { node.vx = 0; node.vy = 0 }
      simulation.alphaTarget(0).alpha(0).stop()
      mounted = true
      updateAppearance()
      return
    }
    if (saved && saved.signature === graphViewSignature(next, settings) && saved.nodes.length === model.nodes.length && saved.width > 0 && saved.height > 0 &&
      [saved.width, saved.height, saved.transform.k, saved.transform.x, saved.transform.y].every(Number.isFinite) && saved.transform.k >= MIN_ZOOM && saved.transform.k <= MAX_ZOOM) {
      const positions = new Map(saved.nodes.map(node => [node.id, node]))
      if (model.nodes.every(node => { const position = positions.get(node.id); return position && Number.isFinite(position.x) && Number.isFinite(position.y) })) {
        for (const node of model.nodes) {
          const position = positions.get(node.id)!
          node.x = position.x; node.y = position.y; node.vx = 0; node.vy = 0
        }
        simulation.alphaTarget(0).alpha(0).stop()
        const x = saved.transform.x + (size.width - saved.width) / 2 * (1 - saved.transform.k)
        const y = saved.transform.y + (size.height - saved.height) / 2 * (1 - saved.transform.k)
        surface.call(zoomBehavior.transform, zoomIdentity.translate(x, y).scale(saved.transform.k))
        startEntrance()
        mounted = true
        updateAppearance()
        return
      }
    }
    // 首次显示前求解至冷却阈值，避免先展示中间布局、结束后又缩小视口。
    const initialTicks = Math.ceil(Math.log(simulation.alphaMin()) / Math.log(1 - simulation.alphaDecay()))
    simulation.alphaTarget(0).alpha(1).tick(initialTicks)
    if (planEntrance && !preference.matches && model.nodes.length > 1) {
      entrancePositions = model.nodes.map(node => ({ id: node.id, x: node.x ?? 0, y: node.y ?? 0 }))
      const entrance = prepareEntrance(simulation, model.nodes)
      fitViewport()
      playback = { entrance, startedAt: performance.now() }
      applyEntrance(model.nodes, entrance, 0)
    } else {
      fitViewport()
      startEntrance()
    }
    mounted = true
    updateAppearance()
  }

  function pickNode(x: number, y: number) {
    const world = transform.invert([x, y])
    let node: QuartzNode | undefined, nearest = 16 / transform.k
    for (const candidate of model.nodes) {
      if (!visibleNodeIds.has(candidate.id)) continue
      const distance = Math.hypot((candidate.x ?? 0) + size.width / 2 - world[0], (candidate.y ?? 0) + size.height / 2 - world[1])
      if (distance < nearest) { node = candidate; nearest = distance }
    }
    return node && Math.hypot((node.x ?? 0) + size.width / 2 - world[0], (node.y ?? 0) + size.height / 2 - world[1]) <=
      Math.max(visualRadius(node), 10 / transform.k) ? node : undefined
  }

  let dragOrigin: { x: number; y: number; dx: number; dy: number } | null = null
  type DragEvent = D3DragEvent<HTMLCanvasElement, unknown, QuartzNode>
  surface.call(drag<HTMLCanvasElement, unknown, QuartzNode>()
    .container(() => canvas)
    .subject((event) => pickNode(event.x, event.y)!)
    .on('start', (event: DragEvent) => {
      cancelPlayback()
      dragging = true
      const node = event.subject
      node.fx = node.x; node.fy = node.y
      dragOrigin = { x: node.x ?? 0, y: node.y ?? 0, dx: 0, dy: 0 }
      if (hoveredId !== node.id) {
        hoveredId = node.id
        updateAppearance()
      }
      syncCursor()
      if (!preference.matches) simulation.alphaTarget(0.3).restart()
    })
    .on('drag', (event: DragEvent) => {
      if (!dragOrigin) return
      dragOrigin.dx = event.x - dragOrigin.x; dragOrigin.dy = event.y - dragOrigin.y
      event.subject.fx = dragOrigin.x + dragOrigin.dx / transform.k
      event.subject.fy = dragOrigin.y + dragOrigin.dy / transform.k
      if (preference.matches) { event.subject.x = event.subject.fx; event.subject.y = event.subject.fy }
      geometryVersion++
      requestRender()
    })
    .on('end', (event: DragEvent) => {
      simulation.alphaTarget(0)
      event.subject.fx = null; event.subject.fy = null
      dragging = false
      if (dragOrigin && Math.hypot(dragOrigin.dx, dragOrigin.dy) <= 4) options.onSelect(event.subject.id)
      dragOrigin = null
      const pointer = event.sourceEvent as { clientX?: number; clientY?: number } | undefined
      if (pointer && typeof pointer.clientX === 'number' && typeof pointer.clientY === 'number') {
        const bounds = canvas.getBoundingClientRect()
        hoveredId = pickNode(pointer.clientX - bounds.left, pointer.clientY - bounds.top)?.id ?? null
      } else {
        hoveredId = null
      }
      syncCursor()
      updateAppearance()
    }))

  const zoomBehavior = zoom<HTMLCanvasElement, unknown>()
    .extent(() => [[0, 0], [size.width, size.height]])
    .scaleExtent([MIN_ZOOM, MAX_ZOOM])
    .on('zoom', ({ transform: next }: { transform: ZoomTransform }) => {
      smoothCamera = null
      const scaleChanged = next.k !== transform.k
      transform = next
      stage.scale.set(next.k); stage.position.set(next.x, next.y)
      if (scaleChanged) {
        for (const item of nodeRenderData) {
          const hitRadius = Math.max(visualRadius(item.node, item.node.id === hoveredId), 10 / next.k)
          item.gfx.hitArea = new Circle(0, 0, hitRadius)
          item.hitRadius = hitRadius
        }
        syncZoomLabels()
      } else {
        requestRender()
      }
    })
  surface.call(zoomBehavior).on('dblclick.zoom', null).on('wheel.zoom', null)
  const smoothWheel = (event: WheelEvent) => {
    event.preventDefault()
    stopEntrance()
    const bounds = canvas.getBoundingClientRect()
    const sx = event.clientX - bounds.left
    const sy = event.clientY - bounds.top
    const delta = event.deltaMode === 1 ? event.deltaY * 16 : event.deltaMode === 2 ? event.deltaY * 120 : event.deltaY
    const clamped = Math.max(-240, Math.min(240, delta))
    const factor = Math.pow(2, -clamped * (event.ctrlKey ? 0.012 : 0.0042))
    const base = smoothCamera ?? { k: transform.k, x: transform.x, y: transform.y }
    const nextK = Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, base.k * factor))
    const wx = (sx - base.x) / base.k
    const wy = (sy - base.y) / base.k
    smoothCamera = { k: nextK, x: sx - wx * nextK, y: sy - wy * nextK }
    if (!dragging && !panning) {
      const under = pickNode(sx, sy)?.id ?? null
      if (under !== hoveredId) {
        hoveredId = under
        syncCursor()
        updateAppearance()
      }
    }
    requestRender()
  }
  const onCanvasPointerDown = (event: PointerEvent) => {
    if (event.button !== 0 || dragging) return
    const bounds = canvas.getBoundingClientRect()
    if (!pickNode(event.clientX - bounds.left, event.clientY - bounds.top)) {
      panning = true
      syncCursor()
    }
  }
  const onWindowPointerUp = () => {
    if (!panning) return
    panning = false
    syncCursor()
  }
  canvas.addEventListener('wheel', smoothWheel, { passive: false })
  canvas.addEventListener('pointerdown', onCanvasPointerDown)
  window.addEventListener?.('pointerup', onWindowPointerUp)
  window.addEventListener?.('pointercancel', onWindowPointerUp)
  const backgroundClick = (event: MouseEvent) => {
    if (event.defaultPrevented || dragging) return
    const bounds = canvas.getBoundingClientRect()
    if (!pickNode(event.clientX - bounds.left, event.clientY - bounds.top)) options.onSelect(null)
  }
  canvas.addEventListener('click', backgroundClick)
  canvas.addEventListener('mousedown', focusCanvas)
  function focusCanvas() { host.focus({ preventScroll: true }) }

  function panToMinimapPoint(event: PointerEvent) {
    if (!minimapCanvas || !minimapLayout) return
    const rect = minimapCanvas.getBoundingClientRect()
    if (!rect.width || !rect.height) return
    const mx = Math.max(0, Math.min(rect.width, event.clientX - rect.left))
    const my = Math.max(0, Math.min(rect.height, event.clientY - rect.top))
    const target = minimapToWorld(mx, my, minimapLayout)
    const tx = size.width / 2 - (target.x + size.width / 2) * transform.k
    const ty = size.height / 2 - (target.y + size.height / 2) * transform.k
    cancelPlayback()
    if (preference.matches) {
      surface.call(zoomBehavior.transform, zoomIdentity.translate(tx, ty).scale(transform.k))
    } else {
      smoothCamera = { k: transform.k, x: tx, y: ty }
      requestRender()
    }
  }
  const onMinimapDown = (event: PointerEvent) => {
    if (event.button !== 0 || !minimapCanvas) return
    event.preventDefault()
    minimapDragging = true
    minimapCanvas.setPointerCapture?.(event.pointerId)
    panToMinimapPoint(event)
  }
  const onMinimapMove = (event: PointerEvent) => {
    if (!minimapDragging) return
    panToMinimapPoint(event)
  }
  const onMinimapUp = (event: PointerEvent) => {
    if (!minimapDragging) return
    minimapDragging = false
    if (minimapCanvas?.hasPointerCapture?.(event.pointerId)) {
      minimapCanvas.releasePointerCapture(event.pointerId)
    }
  }
  if (minimapCanvas) {
    minimapCanvas.addEventListener('pointerdown', onMinimapDown)
    minimapCanvas.addEventListener('pointermove', onMinimapMove)
    minimapCanvas.addEventListener('pointerup', onMinimapUp)
    minimapCanvas.addEventListener('pointercancel', onMinimapUp)
  }

  function fitViewport() {
    if (!model.nodes.length) return
    let scale = 1, left = 0, right = 0, top = 0, bottom = 0
    for (let i = 0; i < 4; i++) {
      // 聚焦展开全名只影响阅读，不改变适配范围或挤小整张图。
      left = Math.min(...nodeRenderData.map(({ node, overviewWidth }) => (node.x ?? 0) - Math.max(node.radius * settings.nodeScale, overviewWidth / scale / 2)))
      right = Math.max(...nodeRenderData.map(({ node, overviewWidth }) => (node.x ?? 0) + Math.max(node.radius * settings.nodeScale, overviewWidth / scale / 2)))
      top = Math.min(...model.nodes.map((node) => (node.y ?? 0) - node.radius * settings.nodeScale))
      bottom = Math.max(...model.nodes.map((node) => (node.y ?? 0) + node.radius * settings.nodeScale + 23 / scale))
      scale = Math.max(0.2, Math.min(1.5, Math.max(1, size.width - 100) / Math.max(1, right - left),
        Math.max(1, size.height - 120) / Math.max(1, bottom - top)))
    }
    const next = zoomIdentity.translate(size.width / 2 - (size.width / 2 + (left + right) / 2) * scale,
      size.height / 2 - (size.height / 2 + (top + bottom) / 2) * scale).scale(scale)
    surface.call(zoomBehavior.transform, next)
  }

  simulation.on('tick.render', () => {
    geometryVersion++
    requestRender()
  }).on('end.render', () => {
    if (!playback) entrancePositions = null
    geometryVersion++
    requestRender()
  })
  function motionPreference() {
    if (preference.matches) {
      if (playback) {
        applyEntrance(model.nodes, playback.entrance, playback.entrance.duration)
        geometryVersion++
      }
      playback = null
      simulation.stop().alphaTarget(0); tweens.removeAll(); entrancePositions = null
      updateAppearance()
    }
    else requestRender()
  }
  preference.addEventListener('change', motionPreference)
  const themeObserver = new MutationObserver(() => {
    palette = readPalette()
    for (const item of [...nodeRenderData, ...linkRenderData]) item.label.style.fontFamily = palette.fontFamily
    requestRender()
  })
  themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'class', 'style'] })
  function destroy() {
    if (disposed) return
    saveView()
    disposed = true
    playback = null
    simulation.stop().on('tick.render', null).on('end.render', null)
    tweens.removeAll(); themeObserver.disconnect(); preference.removeEventListener('change', motionPreference)
    if (frame !== null) cancelAnimationFrame(frame)
    surface.on('.drag', null).on('.zoom', null)
    if (dragging) { select(window).on('mousemove.drag mouseup.drag', null); dragEnable(window, true) }
    canvas.removeEventListener('wheel', smoothWheel)
    canvas.removeEventListener('pointerdown', onCanvasPointerDown)
    window.removeEventListener?.('pointerup', onWindowPointerUp)
    window.removeEventListener?.('pointercancel', onWindowPointerUp)
    canvas.removeEventListener('click', backgroundClick); canvas.removeEventListener('mousedown', focusCanvas)
    if (minimapCanvas) {
      minimapCanvas.removeEventListener('pointerdown', onMinimapDown)
      minimapCanvas.removeEventListener('pointermove', onMinimapMove)
      minimapCanvas.removeEventListener('pointerup', onMinimapUp)
      minimapCanvas.removeEventListener('pointercancel', onMinimapUp)
      const ctx = minimapCanvas.getContext('2d')
      ctx?.clearRect(0, 0, minimapCanvas.width, minimapCanvas.height)
    }
    app.destroy(true, { children: true, texture: true, textureSource: true })
  }
  try { mountModel(data) } catch (error) { destroy(); throw error }

  return {
    setData(next, update) {
      if (graphViewSignature(next, settings) === graphViewSignature(currentData, settings)) { currentData = next; return }
      saveView(update?.preserveView); currentData = next
      mountModel(next, { preserveView: update?.preserveView ?? false })
    },
    setLiveOnly(next, nextKeepIsolatedUser = keepIsolatedUser) {
      if (next === liveOnly && nextKeepIsolatedUser === keepIsolatedUser) return
      liveOnly = next
      keepIsolatedUser = nextKeepIsolatedUser
      visibleNodeIds = new Set(visibleGraph(currentData, liveOnly, keepIsolatedUser).nodes.map(node => node.id))
      hoveredId = null; focusId = null; canvas.title = ''; syncCursor()
      geometryVersion++
      updateAppearance()
    },
    setSelected(id) { selectedId = id; updateAppearance() },
    setFocus(id) { focusId = id; updateAppearance() },
    configure(next) {
      const physicsChanged = ['nodeScale', 'repelForce', 'centerForce', 'linkDistance', 'linkForce'].some((key) =>
        settings[key as keyof QuartzGraphSettings] !== next[key as keyof QuartzGraphSettings])
      if (physicsChanged) saveView()
      settings = { ...next }
      if (physicsChanged) {
        cancelPlayback()
        configureQuartzForces(simulation, model, settings)
        if (preference.matches) simulation.stop().alpha(1).tick(300)
        else simulation.alpha(0.5).restart()
      }
      geometryVersion++
      updateAppearance()
    },
    resize(width, height) {
      if (width < 1 || height < 1 || (width === size.width && height === size.height)) return
      cancelPlayback()
      size = { width, height }; app.renderer.resize(width, height)
      geometryVersion++
      if (preference.matches) simulation.stop().alpha(1).tick(300)
      else simulation.alpha(0.3).restart()
      fitViewport()
    },
    zoomBy(factor, zoomOptions) {
      if (zoomOptions?.smooth && !preference.matches) {
        stopEntrance()
        const base = smoothCamera ?? { k: transform.k, x: transform.x, y: transform.y }
        const nextK = Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, base.k * factor))
        const cx = size.width / 2, cy = size.height / 2
        const wx = (cx - base.x) / base.k, wy = (cy - base.y) / base.k
        smoothCamera = { k: nextK, x: cx - wx * nextK, y: cy - wy * nextK }
        requestRender()
        return
      }
      surface.call(zoomBehavior.scaleBy, factor, [size.width / 2, size.height / 2])
    },
    panBy(x, y, panOptions) {
      if (panOptions?.smooth && !preference.matches) {
        stopEntrance()
        const base = smoothCamera ?? { k: transform.k, x: transform.x, y: transform.y }
        smoothCamera = { k: base.k, x: base.x + x, y: base.y + y }
        requestRender()
        return
      }
      surface.call(zoomBehavior.translateBy, x / transform.k, y / transform.k)
    },
    centerOn(id) {
      const target = model.nodes.find(node => node.id === id)
      if (!target || !visibleNodeIds.has(id)) return
      const scale = Math.max(transform.k, 1.1)
      const tx = size.width / 2 - ((target.x ?? 0) + size.width / 2) * scale
      const ty = size.height / 2 - ((target.y ?? 0) + size.height / 2) * scale
      if (preference.matches) {
        surface.call(zoomBehavior.transform, zoomIdentity.translate(tx, ty).scale(scale))
      } else {
        cancelPlayback()
        smoothCamera = { k: scale, x: tx, y: ty }
        requestRender()
      }
    },
    fit() { mountModel(currentData, { preservePositions: false, restoreView: false, planEntrance: true }) },
    reset() {
      settings = { ...DEFAULT_QUARTZ_SETTINGS }
      selectedId = null
      mountModel(currentData, { preservePositions: false, restoreView: false, planEntrance: true })
    },
    destroy,
  }
}
