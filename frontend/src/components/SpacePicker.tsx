import { useState } from 'react'
import { useSpaces } from '../hooks/queries'
import { useAuth } from '../store/auth'
import { copy as t } from '../lib/copy'
import { SpaceCreationForm } from './SpaceCreationForm'
import { Button } from './ui'

const spaceNameOrder = new Intl.Collator('zh-CN-u-co-pinyin', { numeric: true })

export function SpacePicker() {
  const spaceId = useAuth(state => state.spaceId)
  const selectSpace = useAuth(state => state.selectSpace)
  const [showCreate, setShowCreate] = useState(false)
  const spaces = useSpaces()
  const orderedSpaces = [...(spaces.data ?? [])].sort((left, right) =>
    spaceNameOrder.compare(left.name, right.name) || Date.parse(left.created_at) - Date.parse(right.created_at),
  )

  const spacePrompt = spaces.isError ? '读取空间失败'
    : spaces.isPending ? '读取空间中'
      : orderedSpaces.length ? '选择记忆空间'
        : '暂无记忆空间'
  const selectedId = orderedSpaces.find(space => space.space_id === spaceId)?.space_id ?? ''

  return (
    <div className="space-y-4">
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <select
          aria-label={t.spaceSettings.switchSpace}
          className="input min-w-0 max-w-xs"
          value={selectedId}
          aria-busy={spaces.isFetching}
          disabled={!orderedSpaces.length}
          onChange={(event) => {
            const id = event.target.value
            if (id) selectSpace(id)
          }}
        >
          <option value="" disabled>{spacePrompt}</option>
          {orderedSpaces.map(space => <option key={space.space_id} value={space.space_id}>{space.name}</option>)}
        </select>
        {!showCreate && (
          <Button type="button" variant="ghost" onClick={() => setShowCreate(true)}>新建空间</Button>
        )}
        {spaces.isError && (
          <Button type="button" variant="ghost" onClick={() => void spaces.refetch()}>重试读取空间</Button>
        )}
      </div>
      {showCreate && (
        <div className="max-w-md border-t border-line/75 pt-4">
          <SpaceCreationForm onCreated={selectSpace} onBack={() => setShowCreate(false)} />
        </div>
      )}
    </div>
  )
}
