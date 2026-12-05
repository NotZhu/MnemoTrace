import { useEffect, useId, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Plus } from 'lucide-react'

import { useSpaces } from '../hooks/queries'
import { SpaceCreationForm } from './SpaceCreationForm'
import { Button, ErrorState, Spinner } from './ui'

const spaceNameOrder = new Intl.Collator('zh-CN-u-co-pinyin', { numeric: true })

export function SpaceSelectionDialog({ onSelect, onExit }: {
  onSelect: (spaceId: string) => void
  onExit: () => void
}) {
  const spaces = useSpaces()
  const [showCreate, setShowCreate] = useState(false)
  const dialogRef = useRef<HTMLDialogElement>(null)
  const headingRef = useRef<HTMLHeadingElement>(null)
  const listRef = useRef<HTMLUListElement>(null)
  const [hasMoreBelow, setHasMoreBelow] = useState(false)
  const titleId = useId()

  const syncScrollFade = () => {
    const list = listRef.current
    if (!list) {
      setHasMoreBelow(false)
      return
    }
    setHasMoreBelow(list.scrollHeight - list.scrollTop - list.clientHeight > 4)
  }

  useEffect(() => {
    const dialog = dialogRef.current
    if (!dialog) return
    dialog.showModal()
    headingRef.current?.focus()
    return () => dialog.close()
  }, [])

  const showForm = !spaces.isPending && !spaces.isError && (showCreate || spaces.data.length === 0)
  const spaceCount = !spaces.isPending && !spaces.isError ? spaces.data.length : 0

  useEffect(() => {
    if (showForm || spaceCount === 0) {
      setHasMoreBelow(false)
      return
    }
    syncScrollFade()
    const list = listRef.current
    if (!list || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(syncScrollFade)
    observer.observe(list)
    return () => observer.disconnect()
  }, [showForm, spaceCount])
  const exitAction = (
    <Button type="button" variant="ghost" className="mr-auto" onClick={onExit}>
      退出登录
    </Button>
  )

  let content
  if (spaces.isPending) {
    content = <Spinner label="正在读取记忆空间…" />
  } else if (spaces.isError) {
    content = <ErrorState message="读取记忆空间失败。" isRetrying={spaces.isFetching}
      onRetry={() => void spaces.refetch()} />
  } else if (showForm) {
    content = (
      <SpaceCreationForm onCreated={onSelect} fallbackAction={exitAction}
        onBack={spaces.data.length ? () => setShowCreate(false) : undefined} />
    )
  } else {
    const orderedSpaces = [...spaces.data].sort((left, right) =>
      spaceNameOrder.compare(left.name, right.name) ||
      Date.parse(left.created_at) - Date.parse(right.created_at),
    )
    content = (
      <>
        <div className="relative">
          <ul
            ref={listRef}
            onScroll={syncScrollFade}
            className="max-h-[min(8.25rem,40dvh)] space-y-2 overflow-y-auto pb-1 pr-0.5"
          >
            {orderedSpaces.map(space => (
              <li key={space.space_id}>
                <button
                  type="button"
                  className="w-full break-words rounded-xl border border-line/75 bg-ink-700/45 px-4 py-3 text-left text-sm transition-colors hover:border-control-line/90 hover:bg-selected focus-visible:outline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-brand-cyan"
                  onClick={() => onSelect(space.space_id)}
                >
                  {space.name}
                </button>
              </li>
            ))}
          </ul>
          <div
            aria-hidden="true"
            className={`pointer-events-none absolute inset-x-0 bottom-0 h-7 bg-gradient-to-t from-ink-800 via-ink-800/75 to-transparent transition-opacity duration-150 ${hasMoreBelow ? 'opacity-100' : 'opacity-0'}`}
          />
        </div>
        <button
          type="button"
          className="mt-2.5 flex w-full items-center justify-center gap-1.5 rounded-xl border border-dashed border-control-line/75 bg-transparent py-2.5 text-sm font-medium text-brand-cyan transition-colors hover:border-brand-cyan hover:bg-selected/55 hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand-cyan"
          onClick={() => setShowCreate(true)}
        >
          <Plus className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>新建空间</span>
        </button>
      </>
    )
  }

  return createPortal(
    <dialog ref={dialogRef} aria-labelledby={titleId}
      className="card m-auto max-h-[calc(100dvh_-_2rem)] w-[calc(100%_-_2rem)] max-w-sm overflow-y-auto p-5 text-foreground backdrop:bg-black/60 backdrop:backdrop-blur-sm sm:p-6"
      onCancel={(event) => {
        event.preventDefault()
        onExit()
      }}>
      <h2 id={titleId} ref={headingRef} tabIndex={-1} className="mb-5 text-lg font-semibold outline-none">
        {showForm ? '新建记忆空间' : '选择记忆空间'}
      </h2>
      {content}
      {!showForm && (
        <div className="mt-5 flex flex-wrap items-center gap-2 border-t border-line/65 pt-4">
          {exitAction}
        </div>
      )}
    </dialog>,
    document.body,
  )
}
