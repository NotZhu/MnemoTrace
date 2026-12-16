import type { QuartzNode } from './model'

/** 小地图的世界坐标到缩略画布映射参数。 */
export interface MinimapLayout {
  centerX: number
  centerY: number
  scale: number
  width: number
  height: number
}

/** 计算当前可见节点在缩略小地图中的居中自适应比例。 */
export function computeMinimapLayout(
  nodes: readonly QuartzNode[],
  visibleNodeIds: ReadonlySet<string>,
  canvasWidth: number,
  canvasHeight: number,
  padding = 12,
): MinimapLayout | null {
  let minX = Infinity
  let maxX = -Infinity
  let minY = Infinity
  let maxY = -Infinity
  let count = 0

  for (const node of nodes) {
    if (!visibleNodeIds.has(node.id)) continue
    const x = node.x ?? 0
    const y = node.y ?? 0
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue
    if (x < minX) minX = x
    if (x > maxX) maxX = x
    if (y < minY) minY = y
    if (y > maxY) maxY = y
    count++
  }

  if (count === 0) return null
  const worldPad = 48
  const spanX = Math.max(180, maxX - minX + worldPad * 2)
  const spanY = Math.max(120, maxY - minY + worldPad * 2)
  const usableW = Math.max(1, canvasWidth - padding * 2)
  const usableH = Math.max(1, canvasHeight - padding * 2)
  const scale = Math.min(usableW / spanX, usableH / spanY)

  return {
    centerX: (minX + maxX) / 2,
    centerY: (minY + maxY) / 2,
    scale,
    width: canvasWidth,
    height: canvasHeight,
  }
}

/** 将节点局部坐标（以画布中心为原点）投影到小地图像素坐标。 */
export function worldToMinimap(x: number, y: number, layout: MinimapLayout): { x: number; y: number } {
  return {
    x: layout.width / 2 + (x - layout.centerX) * layout.scale,
    y: layout.height / 2 + (y - layout.centerY) * layout.scale,
  }
}

/** 将小地图上的点击像素坐标反算回节点局部坐标。 */
export function minimapToWorld(mx: number, my: number, layout: MinimapLayout): { x: number; y: number } {
  return {
    x: layout.centerX + (mx - layout.width / 2) / layout.scale,
    y: layout.centerY + (my - layout.height / 2) / layout.scale,
  }
}
