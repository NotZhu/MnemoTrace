import { useEffect, useId, useRef, useState } from 'react'
import { Check, ChevronDown, Plus, Search } from 'lucide-react'
import { useSpaces } from '../hooks/queries'
import { useAuth } from '../store/auth'
import { copy as t } from '../lib/copy'
import { Modal } from './Modal'
import { SpaceCreationForm } from './SpaceCreationForm'

const spaceNameOrder = new Intl.Collator('zh-CN-u-co-pinyin', { numeric: true })

export function SpacePicker({ currentName }: { currentName?: string } = {}) {
  const spaceId = useAuth(state => state.spaceId)
  const selectSpace = useAuth(state => state.selectSpace)
  const [menuOpen, setMenuOpen] = useState(false)
  const [searchQuery, setSearchQuery] = useState('')
  const [showCreate, setShowCreate] = useState(false)
  const wrapRef = useRef<HTMLDivElement>(null)
  const menuId = useId()
  const spaces = useSpaces()

  const orderedSpaces = [...(spaces.data ?? [])].sort((left, right) =>
    spaceNameOrder.compare(left.name, right.name) || Date.parse(left.created_at) - Date.parse(right.created_at),
  )
  const trimmedSearch = searchQuery.trim().toLowerCase()
  const visibleSpaces = trimmedSearch
    ? orderedSpaces.filter(space => space.name.toLowerCase().includes(trimmedSearch))
    : orderedSpaces

  const selectedSpace = orderedSpaces.find(space => space.space_id === spaceId) ?? null
  const triggerLabel = spaces.isError
    ? '读取空间失败'
    : spaces.isPending
      ? (currentName || '读取空间中')
      : selectedSpace?.name ?? currentName ?? (orderedSpaces.length ? '选择记忆空间' : '暂无记忆空间')

  useEffect(() => {
    if (!menuOpen) {
      setSearchQuery('')
      return
    }
    const onPointerDown = (event: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(event.target as Node)) {
        setMenuOpen(false)
      }
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setMenuOpen(false)
    }
    document.addEventListener('mousedown', onPointerDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('mousedown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [menuOpen])

  return (
    <div ref={wrapRef} className="relative inline-flex items-center gap-1.5">
      <button
        type="button"
        aria-label={t.spaceSettings.switchSpace}
        aria-haspopup="listbox"
        aria-expanded={menuOpen}
        aria-controls={menuId}
        aria-busy={spaces.isFetching}
        disabled={spaces.isPending && !orderedSpaces.length && !currentName}
        onClick={() => setMenuOpen(open => !open)}
        className="inline-flex h-8 max-w-[160px] items-center gap-2 rounded-[10px] border border-line/45 bg-ink-700/80 pl-3 pr-2.5 text-[13px] font-medium text-foreground transition-colors hover:bg-selected/65 disabled:cursor-not-allowed disabled:opacity-60 focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
      >
        <span className="truncate">{triggerLabel}</span>
        <ChevronDown
          aria-hidden="true"
          className={`h-3.5 w-3.5 shrink-0 text-ghost transition-transform duration-150 ${menuOpen ? 'rotate-180' : ''}`}
          strokeWidth={1.75}
        />
      </button>

      {spaces.isError && (
        <button
          type="button"
          onClick={() => void spaces.refetch()}
          className="rounded-lg px-2.5 py-1.5 text-xs font-medium text-brand-cyan transition-colors hover:bg-selected/60"
        >
          重试读取空间
        </button>
      )}

      {menuOpen && (
        <div
          id={menuId}
          role="listbox"
          aria-label={t.spaceSettings.switchSpace}
          className="absolute right-0 top-[calc(100%+6px)] z-30 min-w-[168px] max-w-[220px] rounded-2xl border border-line/40 bg-ink-800 p-1.5 shadow-[0_12px_32px_-10px_rgb(15_23_42/16%),0_2px_8px_-2px_rgb(15_23_42/6%)]"
        >
          <div className="flex w-full items-center gap-1.5 rounded-[10px] px-3 py-1.5 text-[13px] text-foreground">
            <Search aria-hidden="true" className="h-3.5 w-3.5 shrink-0 text-ghost" strokeWidth={1.8} />
            <input
              type="text"
              value={searchQuery}
              onChange={(event) => setSearchQuery(event.target.value)}
              placeholder="搜索空间…"
              aria-label="搜索空间"
              className="min-w-0 flex-1 bg-transparent text-[13px] text-foreground outline-none placeholder:text-ghost/70"
            />
          </div>

          <div className="my-1 h-px bg-line/30" />

          {visibleSpaces.length > 0 ? (
            <div className="max-h-56 overflow-y-auto">
              {visibleSpaces.map(space => {
                const active = space.space_id === spaceId
                return (
                  <button
                    key={space.space_id}
                    type="button"
                    role="option"
                    aria-selected={active}
                    onClick={() => {
                      setMenuOpen(false)
                      if (space.space_id !== spaceId) selectSpace(space.space_id)
                    }}
                    className="flex w-full items-center justify-between gap-3 rounded-[10px] px-3 py-1.5 text-left text-[13px] text-foreground transition-colors hover:bg-selected/55"
                  >
                    <span className="truncate">{space.name}</span>
                    {active && <Check aria-hidden="true" className="h-3.5 w-3.5 shrink-0 text-foreground/80" strokeWidth={1.7} />}
                  </button>
                )
              })}
            </div>
          ) : (
            <div className="px-3 py-1.5 text-xs text-ghost">
              {spaces.isError ? '读取空间失败' : trimmedSearch ? '没有匹配的空间' : '暂无记忆空间'}
            </div>
          )}

          <div className="my-1 h-px bg-line/30" />

          <button
            type="button"
            onClick={() => {
              setMenuOpen(false)
              setShowCreate(true)
            }}
            className="flex w-full items-center gap-1.5 rounded-[10px] px-3 py-1.5 text-left text-[13px] font-medium text-brand-cyan transition-colors hover:bg-selected/55"
          >
            <Plus aria-hidden="true" className="h-3.5 w-3.5 shrink-0" strokeWidth={1.8} />
            <span>新建空间</span>
          </button>
        </div>
      )}

      <Modal
        open={showCreate}
        title="新建记忆空间"
        size="sm"
        compact
        onClose={() => setShowCreate(false)}
      >
        {showCreate && (
          <SpaceCreationForm
            onCreated={(createdId) => {
              setShowCreate(false)
              void spaces.refetch?.()
              selectSpace(createdId)
            }}
            onBack={() => setShowCreate(false)}
          />
        )}
      </Modal>
    </div>
  )
}
