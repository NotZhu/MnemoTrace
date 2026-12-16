import { useEffect, useRef } from 'react'

const FADE_EDGE_THRESHOLD = 2

/**
 * 计算容器顶部与底部是否仍有可滚动内容，直接同步到 data-fade-top / data-fade-bottom。
 *
 * @param contentKey 影响列表高度的依赖值（如条目数或会话标识），变化时重新测量。
 * @returns 绑定到滚动容器的 ref。
 */
export function useScrollFade<T extends HTMLElement = HTMLDivElement>(contentKey?: string | number) {
  const ref = useRef<T>(null)

  useEffect(() => {
    const el = ref.current
    if (!el || typeof el.addEventListener !== 'function') return

    const update = () => {
      const top = el.scrollTop > FADE_EDGE_THRESHOLD
      const bottom = el.scrollHeight - el.clientHeight - el.scrollTop > FADE_EDGE_THRESHOLD
      el.dataset.fadeTop = top ? 'true' : 'false'
      el.dataset.fadeBottom = bottom ? 'true' : 'false'
    }

    update()
    el.addEventListener('scroll', update, { passive: true })

    let resizeObserver: ResizeObserver | null = null
    if (typeof ResizeObserver !== 'undefined') {
      resizeObserver = new ResizeObserver(update)
      resizeObserver.observe(el)
    }

    let mutationObserver: MutationObserver | null = null
    if (typeof MutationObserver !== 'undefined') {
      mutationObserver = new MutationObserver(update)
      mutationObserver.observe(el, { childList: true, subtree: true })
    }

    return () => {
      el.removeEventListener('scroll', update)
      resizeObserver?.disconnect()
      mutationObserver?.disconnect()
    }
  }, [contentKey])

  return ref
}
