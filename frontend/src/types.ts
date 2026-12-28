import type { components } from '../../clients/typescript/src/generated/openapi'
import type { Category } from './generated/memory-contract'
export type { Category } from './generated/memory-contract'

export interface FactMetadata {
  categories: Category[]
}

export type EntityType = components['schemas']['EntityType']

export interface GraphNode {
  id: string
  name: string
  type: EntityType
  createdAt: string
}

export interface GraphEdge {
  source: string
  target: string
  predicate: string
  live: boolean
  fact_id?: string
  fact_text?: string
  valid_at?: components['schemas']['TemporalResponse'] | null
  invalid_at?: components['schemas']['TemporalResponse'] | null
  status?: components['schemas']['GraphEdge']['status']
}

export interface GraphData {
  nodes: GraphNode[]
  edges: GraphEdge[]
}

export interface GraphView extends GraphData {
  has_more: boolean
}

export type ProfileSection = keyof components['schemas']['ProfileData']
export type ProfileEntry = components['schemas']['ProfileItem']
