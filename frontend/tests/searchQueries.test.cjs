const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const esbuild = require('esbuild')
const reactQuery = require('@tanstack/react-query')

const source = esbuild.buildSync({
  entryPoints: [path.resolve(__dirname, '../src/hooks/queries.ts')],
  bundle: true, platform: 'node', format: 'cjs', write: false,
  external: ['react', '@tanstack/react-query', '../lib/api', '../store/auth'],
}).outputFiles[0].text

function setup() {
  let namespace = 'synthetic-space-a'
  const useAuth = selector => selector({spaceId:namespace})
  useAuth.getState = () => ({spaceId:namespace})
  const moduleData = {exports:{}}
  vm.runInNewContext(source,{module:moduleData,exports:moduleData.exports,require:name=>{
    if(name==='react') return require('react')
    if(name==='@tanstack/react-query') return {...reactQuery,useQuery:options=>options}
    if(name==='../store/auth') return {useAuth}
    if(name==='../lib/api') return {api:{memories:()=>new Promise(()=>{})}}
    throw new Error(name)
  }})
  const hooks = moduleData.exports
  const client = new reactQuery.QueryClient({defaultOptions:{queries:{staleTime:Infinity,retry:false,gcTime:0}}})
  const data={facts:[{id:'synthetic-fact'}],episodes:[]}
  const initial={kind:'outcomes',q:'before'}
  client.setQueryData(hooks.qk.memories(initial),data)
  const observer=new reactQuery.QueryObserver(client,hooks.useMemories(initial,{keepPreviousData:true}))
  const unsubscribe=observer.subscribe(()=>{})
  return {observer,data,hooks,client,setNamespace:value=>{namespace=value},cleanup:()=>{unsubscribe();observer.destroy();client.clear()}}
}

test('搜索新词时保留同一空间的上一页结果，不进入整页首次加载状态',()=>{
  const s=setup()
  try {
    s.observer.setOptions(s.hooks.useMemories({kind:'outcomes',q:'after'},{keepPreviousData:true}))
    const result=s.observer.getCurrentResult()
    assert.equal(result.data,s.data)
    assert.equal(result.isPlaceholderData,true)
    assert.equal(result.isLoading,false)
    assert.equal(result.isFetching,true)
  } finally {s.cleanup()}
})
test('切换记忆空间时不显示上一空间的搜索结果',()=>{
  const s=setup()
  try {
    s.setNamespace('synthetic-space-b')
    s.observer.setOptions(s.hooks.useMemories({kind:'outcomes',q:'after'},{keepPreviousData:true}))
    assert.equal(s.observer.getCurrentResult().data,undefined)
    assert.equal(s.observer.getCurrentResult().isPlaceholderData,false)
  } finally {s.cleanup()}
})
test('切换记录类型和未启用选项的调用不保留旧结果',()=>{
  for(const enabled of [true,false]) {
    const s=setup()
    try {
      s.observer.setOptions(s.hooks.useMemories({q:'after'},enabled?{keepPreviousData:true}:undefined))
      assert.equal(s.observer.getCurrentResult().data,undefined)
    } finally {s.cleanup()}
  }
})
