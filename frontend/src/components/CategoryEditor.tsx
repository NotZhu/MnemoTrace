import { useEffect, useId, useRef, useState } from 'react'
import { ChevronDown } from 'lucide-react'

import { CATEGORY_LABELS, CATEGORY_OPTIONS } from '../lib/categories'
import type { Category, FactMetadata } from '../types'

type CategorySelection = Pick<FactMetadata, 'categories'>

export function CategoryBadges({ categories }: CategorySelection) {
  if (!categories.length) return null
  return (
    <span className="inline-flex flex-wrap items-center gap-1 text-xs text-ghost">
      {categories.map(category => (
        <span key={category} className="rounded-md bg-selected px-1.5 py-0.5 text-brand-cyan">
          {CATEGORY_LABELS[category]}
        </span>
      ))}
    </span>
  )
}

function CategoryChoices({ value, onChange }: { value: Category[]; onChange: (value: Category[]) => void }) {
  const toggle = (category: Category) => {
    onChange(value.includes(category) ? value.filter(item => item !== category) : [...value, category])
  }

  return (
    <div className="grid grid-cols-3 gap-1.5">
      {CATEGORY_OPTIONS.map(([category, label]) => {
        const checked = value.includes(category)
        return (
          <button
            key={category}
            type="button"
            role="checkbox"
            aria-checked={checked}
            onClick={() => toggle(category)}
            className={`flex h-[34px] items-center justify-center rounded-xl border px-2 text-[12.5px] font-medium transition-colors ${checked ? 'border-brand-cyan/35 bg-selected text-foreground' : 'border-transparent bg-transparent text-ghost hover:bg-secondary hover:text-foreground'}`}
          >
            <span className="truncate">{label}</span>
          </button>
        )
      })}
    </div>
  )
}

export function CategoryFilter({ value, onChange }: { value: Category[]; onChange: (value: Category[]) => void }) {
  const root = useRef<HTMLDivElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const panelId = useId()
  const [open, setOpen] = useState(false)

  useEffect(() => {
    if (!open) return
    const dismiss = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false)
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      setOpen(false)
      if (root.current?.contains(document.activeElement)) {
        event.preventDefault()
        trigger.current?.focus()
      }
    }
    document.addEventListener('pointerdown', dismiss)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('pointerdown', dismiss)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [open])

  return (
    <div ref={root} className="text-sm sm:relative">
      <button
        ref={trigger}
        type="button"
        aria-controls={open ? panelId : undefined}
        aria-expanded={open}
        onClick={() => setOpen(current => !current)}
        className={`inline-flex h-9 items-center gap-1.5 rounded-[14px] border-0 bg-transparent px-3 text-sm font-medium transition-colors hover:bg-secondary hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan ${value.length ? 'text-foreground' : 'text-ghost'}`}
      >
        <span>{value.length ? `${value.length} 个标签` : '全部标签'}</span>
        <ChevronDown aria-hidden="true" className={`h-4 w-4 shrink-0 text-ghost transition-transform motion-reduce:transition-none ${open ? 'rotate-180' : ''}`} />
      </button>
      {open && (
        <div id={panelId} className="absolute right-0 top-full z-30 mt-2 w-[294px] max-w-full rounded-[22px] border border-line/40 bg-ink-800/90 p-3 shadow-card backdrop-blur-md sm:max-w-none">
          <CategoryChoices value={value} onChange={onChange} />
          <div className="mt-2 flex h-7 items-center justify-between border-t border-line/40 px-1.5 pt-1.5">
            <span className="text-xs text-ghost">{value.length ? `已选 ${value.length} 项` : '全部标签'}</span>
            {value.length > 0 && (
              <button
                type="button"
                className="rounded-lg px-2 py-0.5 text-xs font-medium text-brand-cyan transition-colors hover:bg-secondary hover:text-foreground"
                onClick={() => onChange([])}
              >
                清除
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  )
}
