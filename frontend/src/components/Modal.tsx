import { useId, useLayoutEffect, useRef, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { X } from 'lucide-react'

import { copy as t } from '../lib/copy'
import { Button } from './ui'

export function Modal({
  open,
  onClose,
  title,
  children,
  footer,
  compact = false,
  placement = 'center',
  hideClose = false,
  centeredTitle = false,
  size = 'default',
}: {
  open: boolean
  onClose: () => void
  title: ReactNode
  children: ReactNode
  footer?: ReactNode
  compact?: boolean
  placement?: 'center' | 'drawer'
  hideClose?: boolean
  centeredTitle?: boolean
  size?: 'default' | 'sm'
}) {
  const dialogRef = useRef<HTMLDialogElement>(null)
  const titleId = useId()

  useLayoutEffect(() => {
    const dialog = dialogRef.current
    if (!open || !dialog) return
    const trigger = document.activeElement
    dialog.showModal()
    return () => {
      dialog.close()
      if (trigger instanceof HTMLElement && trigger.isConnected && document.activeElement !== trigger) {
        trigger.focus({ preventScroll: true })
      }
    }
  }, [open])

  if (!open) return null

  const isDrawer = placement === 'drawer'

  return createPortal(
    <dialog
      ref={dialogRef}
      aria-labelledby={titleId}
      className="fixed inset-0 m-0 h-full max-h-none w-full max-w-none overflow-visible border-0 bg-transparent p-0 text-inherit backdrop:bg-transparent"
      onCancel={(event) => {
        event.preventDefault()
        onClose()
      }}
    >
      <div
        className={
          isDrawer
            ? 'relative flex h-full justify-end p-3'
            : 'relative grid h-full place-items-center p-4'
        }
      >
        <div aria-hidden="true" className="absolute inset-0 bg-black/50 backdrop-blur-sm" onClick={onClose} />
        <div
          className={
            isDrawer
              ? 'relative z-10 flex h-full w-full max-w-[440px] flex-col overflow-hidden rounded-[24px] border border-line/70 bg-ink-800/95 p-5 shadow-card backdrop-blur-md animate-fade-up sm:p-6'
              : `card relative z-10 flex max-h-[85dvh] w-full ${size === 'sm' ? 'max-w-[360px] rounded-[18px] p-5' : `max-w-lg ${compact ? 'p-5 pb-4 sm:p-6 sm:pb-4' : 'p-5 sm:p-6'}`} flex-col overflow-hidden animate-fade-up`
          }
        >
          <div className={`${size === 'sm' ? 'mb-3.5' : 'mb-4'} flex shrink-0 items-center gap-3 ${centeredTitle ? 'justify-center' : 'justify-between'}`}>
            <h3 id={titleId} className={isDrawer || size === 'sm' ? 'text-[15px] font-semibold tracking-tight' : 'text-base font-semibold'}>{title}</h3>
            {!hideClose && (
              <button
                type="button"
                onClick={onClose}
                aria-label={t.common.close}
                className={
                  isDrawer
                    ? 'grid h-7 w-7 place-items-center rounded-full bg-ink-700/80 text-ghost transition hover:bg-selected hover:text-foreground'
                    : 'rounded-lg p-1 text-ghost transition hover:bg-selected/60 hover:text-foreground'
                }
              >
                <X aria-hidden="true" className={isDrawer ? 'h-3.5 w-3.5' : size === 'sm' ? 'h-4 w-4' : 'h-5 w-5'} />
              </button>
            )}
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto pr-0.5">{children}</div>
          {footer && <div className={`${compact ? 'mt-4' : 'mt-6'} flex shrink-0 justify-end gap-2`}>{footer}</div>}
        </div>
      </div>
    </dialog>,
    document.body,
  )
}

export function ConfirmDialog({
  open,
  onClose,
  onConfirm,
  title,
  body,
  confirmLabel,
  danger = false,
  loading = false,
  confirmDisabled = false,
  compact = false,
  minimal = false,
}: {
  open: boolean
  onClose: () => void
  onConfirm: () => void
  title: string
  body: ReactNode
  confirmLabel?: string
  danger?: boolean
  loading?: boolean
  confirmDisabled?: boolean
  compact?: boolean
  minimal?: boolean
}) {
  return (
    <Modal
      open={open}
      onClose={onClose}
      title={title}
      compact={compact || minimal}
      hideClose={minimal}
      centeredTitle={minimal}
      size={minimal ? 'sm' : 'default'}
      footer={
        <>
          {minimal ? (
            <button
              type="button"
              onClick={onClose}
              className="rounded-xl px-4 py-2 text-sm font-medium text-ghost transition hover:bg-selected/60 hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
            >
              {t.common.cancel}
            </button>
          ) : (
            <Button variant="ghost" onClick={onClose}>
              {t.common.cancel}
            </Button>
          )}
          <Button variant={danger ? 'danger' : 'primary'} loading={loading} disabled={confirmDisabled} onClick={onConfirm}>
            {confirmLabel ?? t.common.confirm}
          </Button>
        </>
      }
    >
      <div className="text-sm leading-relaxed text-slate-300">{body}</div>
    </Modal>
  )
}
