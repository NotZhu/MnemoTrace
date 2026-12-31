/*
 * Adapted from Quartz graph.inline.ts, MIT License, Copyright (c) 2021 jackyzha0.
 * Upstream revision and full license: ../../../vendor/quartz/.
 */
import { forceCollide, forceLink, forceManyBody, forceSimulation, forceX, forceY } from 'd3'
import type { Simulation, SimulationLinkDatum, SimulationNodeDatum } from 'd3'
import type { GraphData, GraphEdge, GraphNode } from '../../types'
import type { QuartzGraphSettings } from './types'

export interface QuartzNode extends GraphNode, SimulationNodeDatum { radius: number }
export interface QuartzLink extends SimulationLinkDatum<QuartzNode> {
  source: QuartzNode
  target: QuartzNode
  record: GraphEdge
}
export interface QuartzModel { nodes: QuartzNode[]; links: QuartzLink[]; forceLinks: QuartzLink[] }

const MIN_NODE_RADIUS = 2.2
const MAX_NODE_RADIUS = 13.5
const EXTRA_FACT_WEIGHT = 0.45
const MAX_EXTRA_FACTS_PER_PAIR = 4

function pairKeyOf(a: string, b: string): string {
  return a < b ? `${a}\0${b}` : `${b}\0${a}`
}

function factSignature(record: GraphEdge): string {
  if (record.fact_id) return `id:${record.fact_id}`
  return `txt:${record.predicate}\0${record.fact_text?.trim() ?? ''}`
}

/** 按去重邻居数与额外不同事实数计算节点基准半径（对数拉伸并封顶，兼顾一对多与多对多层次）。 */
function computeNodeRadius(neighborCount: number, extraFacts: number): number {
  const connectivity = neighborCount + extraFacts * EXTRA_FACT_WEIGHT
  return Math.min(MAX_NODE_RADIUS, MIN_NODE_RADIUS + Math.log1p(connectivity) * 2.55)
}

export function createQuartzModel(data: GraphData, previous: QuartzNode[] = []): QuartzModel {
  const positions = new Map(previous.map((node) => [node.id, node]))
  const nodes = data.nodes.map((node) => {
    const old = positions.get(node.id)
    return { ...node, radius: MIN_NODE_RADIUS, ...(old ? { x: old.x, y: old.y, vx: old.vx, vy: old.vy } : {}) }
  })
  const index = new Map(nodes.map((node) => [node.id, node]))
  const neighbors = new Map(nodes.map((node) => [node.id, new Set<string>()]))
  const pairFacts = new Map<string, { a: string; b: string; facts: Set<string> }>()
  const links = data.edges.flatMap((record) => {
    const source = index.get(record.source), target = index.get(record.target)
    if (!source || !target) return []
    if (source !== target) {
      neighbors.get(source.id)!.add(target.id)
      neighbors.get(target.id)!.add(source.id)
      const key = pairKeyOf(source.id, target.id)
      let entry = pairFacts.get(key)
      if (!entry) {
        entry = { a: source.id, b: target.id, facts: new Set<string>() }
        pairFacts.set(key, entry)
      }
      entry.facts.add(factSignature(record))
    }
    return [{ source, target, record: { ...record } }]
  })
  const extraFactsByNode = new Map<string, number>()
  for (const { a, b, facts } of pairFacts.values()) {
    const extra = Math.min(MAX_EXTRA_FACTS_PER_PAIR, Math.max(0, facts.size - 1))
    if (!extra) continue
    extraFactsByNode.set(a, (extraFactsByNode.get(a) ?? 0) + extra)
    extraFactsByNode.set(b, (extraFactsByNode.get(b) ?? 0) + extra)
  }
  for (const node of nodes) {
    node.radius = computeNodeRadius(neighbors.get(node.id)!.size, extraFactsByNode.get(node.id) ?? 0)
  }
  const seen = new Set<string>()
  // 同一对实体的多条事实全部绘制，只在弹簧计算中合并，避免重复事实改变牵引强度。
  const forceLinks = links.filter(({ source, target }) => {
    if (source === target) return false
    const key = pairKeyOf(source.id, target.id)
    if (seen.has(key)) return false
    seen.add(key); return true
  })
  return { nodes, links, forceLinks }
}

const NODE_COLLIDE_PADDING = 8
const CHARGE_DISTANCE_MAX_MIN = 280

export function configureQuartzForces(simulation: Simulation<QuartzNode, QuartzLink>, model: QuartzModel,
  settings: QuartzGraphSettings) {
  simulation
    // 限制电荷斥力作用半径，避免高连接星团在远距离持续推开无关小孤岛。
    .force('charge', forceManyBody<QuartzNode>()
      .strength(-100 * settings.repelForce)
      .distanceMax(Math.max(CHARGE_DISTANCE_MAX_MIN, settings.linkDistance * 3)))
    // 仅使用单节点轴向向心力居中，避免 forceCenter 的全局质心平移在拖拽大团时反向弹飞不相连孤岛。
    .force('center', null)
    .force('x', forceX<QuartzNode>(0).strength(settings.centerForce * 0.1))
    .force('y', forceY<QuartzNode>(0).strength(settings.centerForce * 0.1))
    .force('link', forceLink<QuartzNode, QuartzLink>(model.forceLinks).distance(settings.linkDistance).strength(settings.linkForce))
    // 为节点保留轻微碰撞呼吸间距，避免密集星型图外圈圆点紧贴重叠。
    .force('collide', forceCollide<QuartzNode>((node) => node.radius * settings.nodeScale + NODE_COLLIDE_PADDING).iterations(3))
}

export function createQuartzSimulation(model: QuartzModel, settings: QuartzGraphSettings) {
  const simulation = forceSimulation<QuartzNode>(model.nodes).stop()
  configureQuartzForces(simulation, model, settings)
  return simulation
}
