import { useEffect, useId, useRef, useState, type KeyboardEvent } from 'react'
import { Check, ChevronDown } from 'lucide-react'

export function FilterSelect<T extends string>({ label, value, options, onChange,
  disabled = false }: {
  label: string
  value: T
  options: { value: T; label: string }[]
  onChange: (value: T) => void
  disabled?: boolean
}) {
  const id = useId()
  const root = useRef<HTMLDivElement>(null)
  const list = useRef<HTMLUListElement>(null)
  const [open, setOpen] = useState(false)
  const selected = Math.max(0, options.findIndex(option => option.value === value))
  const [active, setActive] = useState(selected)
  const activeIndex = Math.min(active, options.length - 1)
  const expanded = open && !disabled

  useEffect(() => {
    if (disabled) setOpen(false)
  }, [disabled])

  useEffect(() => {
    if (!expanded) return
    const dismiss = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false)
    }
    document.addEventListener('pointerdown', dismiss)
    return () => document.removeEventListener('pointerdown', dismiss)
  }, [expanded])

  useEffect(() => {
    if (expanded) list.current?.querySelector('[data-active="true"]')?.scrollIntoView({ block: 'nearest' })
  }, [expanded, activeIndex])

  const choose = (index: number) => {
    if (disabled) return
    if (options[index]) onChange(options[index].value)
    setOpen(false)
  }
  const keyboard = (event: KeyboardEvent<HTMLButtonElement>) => {
    if (disabled || !options.length) return
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault()
      setActive(open ? (activeIndex + (event.key === 'ArrowDown' ? 1 : -1) + options.length) % options.length : selected)
      setOpen(true)
    } else if (event.key === 'Home' || event.key === 'End') {
      event.preventDefault()
      setActive(event.key === 'Home' ? 0 : options.length - 1)
      setOpen(true)
    } else if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault()
      if (open) choose(activeIndex)
      else { setActive(selected); setOpen(true) }
    } else if (event.key === 'Escape') {
      if (open) { event.preventDefault(); event.stopPropagation(); setOpen(false) }
    } else if (event.key === 'Tab') setOpen(false)
  }

  return (
    <div ref={root} className="relative min-w-0 max-w-[180px]" onBlur={(event) => {
      if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setOpen(false)
    }}>
      <button type="button" role="combobox" aria-label={label}
        aria-haspopup="listbox" aria-expanded={expanded}
        aria-controls={expanded ? `${id}-list` : undefined}
        aria-activedescendant={expanded ? `${id}-option-${activeIndex}` : undefined}
        disabled={disabled}
        onClick={() => { if (!disabled) { setActive(selected); setOpen(!open) } }} onKeyDown={keyboard}
        className="flex h-9 max-w-full items-center gap-1.5 rounded-[14px] border-0 bg-transparent px-3 text-sm font-medium text-ghost outline-none transition-colors hover:bg-secondary hover:text-foreground focus-visible:bg-secondary focus-visible:text-foreground focus-visible:outline-none">
        <span className="min-w-0 truncate">{options[selected]?.label ?? value}</span>
        <ChevronDown aria-hidden="true" className={`h-4 w-4 shrink-0 text-ghost transition-transform motion-reduce:transition-none ${expanded ? 'rotate-180' : ''}`} />
      </button>
      {expanded && (
        <ul ref={list} id={`${id}-list`} role="listbox" aria-label={label} className="absolute right-0 top-full z-30 mt-1 max-h-64 w-44 max-w-[calc(100vw-3rem)] overflow-auto rounded-[22px] border border-line/40 bg-ink-800/90 p-2 text-[13px] shadow-card backdrop-blur-md">
          {options.map((option, index) => (
            <li key={option.value} id={`${id}-option-${index}`} role="option"
              aria-selected={option.value === value} data-active={activeIndex === index}
              className={`flex h-[34px] cursor-pointer items-center justify-between gap-3 rounded-[10px] px-2.5 transition-colors ${activeIndex === index ? 'bg-selected font-medium text-foreground' : 'text-ghost hover:bg-secondary/70 hover:text-foreground'}`}
              onPointerMove={() => setActive(index)} onMouseDown={(event) => event.preventDefault()}
              onClick={() => choose(index)}>
              <span className="min-w-0 truncate">{option.label}</span>
              {option.value === value && <Check aria-hidden="true" className="h-3.5 w-3.5 shrink-0 text-brand-cyan" />}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
