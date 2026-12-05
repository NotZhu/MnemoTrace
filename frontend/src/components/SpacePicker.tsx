import { useState } from 'react'
import { useSpaces } from '../hooks/queries'
import { useAuth } from '../store/auth'
import { SpaceCreationForm } from './SpaceCreationForm'

export function SpacePicker() {
  const { spaceId, selectSpace } = useAuth()
  const [showCreate, setShowCreate] = useState(false)
  const spaces = useSpaces()

  const spacePrompt = spaces.isError ? '读取空间失败'
    : spaces.isPending ? '读取空间中'
      : spaces.data?.length ? '选择记忆空间'
        : '暂无记忆空间'

  return (
    <div className="relative flex min-w-0 items-center gap-2">
      <select aria-label="记忆空间" className="input min-w-0 max-w-48" value={spaceId ?? ''}
        aria-busy={spaces.isFetching}
        disabled={!spaces.data?.length}
        onChange={(event) => selectSpace(event.target.value || null)}>
        <option value="">{spacePrompt}</option>
        {spaces.data?.map(space => <option key={space.space_id} value={space.space_id}>{space.name}</option>)}
      </select>
      <button type="button" className="shrink-0 whitespace-nowrap rounded-lg border border-line px-2 py-1 text-sm"
        aria-expanded={showCreate} onClick={() => setShowCreate(value => !value)}>新建空间</button>
      {spaces.isError && <button type="button" onClick={() => void spaces.refetch()}>重试读取空间</button>}
      {showCreate && (
        <div className="absolute left-0 top-full mt-2 w-60 rounded-lg border border-line bg-ink p-3">
          <SpaceCreationForm onCreated={selectSpace} />
        </div>
      )}
    </div>
  )
}
