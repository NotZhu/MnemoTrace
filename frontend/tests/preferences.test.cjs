const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const {createHash} = require('node:crypto')
const esbuild = require('esbuild')

const source=esbuild.buildSync({
  entryPoints:[path.resolve(__dirname,'../src/store/preferences.ts')],
  bundle:true,platform:'browser',format:'cjs',write:false,
  external:['react','./auth','../lib/api'],
}).outputFiles[0].text
const KEY='mnemotrace.preferences'
const SPACE='a'.repeat(32)
const SERVER='https://synthetic.invalid'
function load(saved,{unavailable=false}={}) {
  const values=new Map(saved===undefined?[]:[[KEY,typeof saved==='string'?saved:JSON.stringify(saved)]])
  const listeners=[],timers=new Map(),events={}
  let auth={ownerId:null,spaceId:null,epoch:0},timerId=0,writes=0
  const useAuth=()=>{}
  useAuth.getState=()=>auth
  useAuth.subscribe=callback=>{listeners.push(callback);return()=>{}}
  const window={addEventListener(name,callback) {events[name]=callback}}
  Object.defineProperty(window,'localStorage',{get() {
    if(unavailable) throw new Error('storage unavailable')
    return {getItem:key=>values.get(key)??null,setItem(key,value) {writes++;values.set(key,value)},removeItem:key=>values.delete(key)}
  }})
  const moduleData={exports:{}}
  vm.runInNewContext(source,{
    module:moduleData,exports:moduleData.exports,window,TextEncoder,
    setTimeout(callback) {timers.set(++timerId,callback);return timerId},clearTimeout:id=>timers.delete(id),
    require(name) {
      if(name==='./auth') return {useAuth}
      if(name==='../lib/api') return {apiBaseUrl:()=>SERVER}
      return require(name)
    },
  })
  const exports=moduleData.exports,store=exports.usePreferences
  return {store,values,exports,events,writes:()=>writes,
    state:()=>store.getState(),flush:exports.flushPreferences,
    login(ownerId,spaceId=SPACE) {
      const old=auth
      auth={ownerId,spaceId:ownerId?spaceId:null,epoch:old.epoch+1}
      listeners.forEach(fn=>fn(auth,old))
      return store.getState().activeScope
    },
  }
}
const savedState=s=>JSON.parse(s.values.get(KEY)).state
const savedVersion=s=>JSON.parse(s.values.get(KEY)).version

test('图谱即时更新、合并写入，离页保存且重新加载恢复，重置也持久化',()=>{
  const s=load()
  s.state().setGraph({nodeScale:1.6})
  s.state().setGraph({nodeScale:1.7,lineWidth:1.1})
  assert.equal(s.state().graph.nodeScale,1.7)
  assert.equal(s.writes(),0)
  s.events.pagehide()
  assert.equal(s.writes(),1)
  const reload=load(s.values.get(KEY))
  assert.equal(reload.state().graph.nodeScale,1.7)
  assert.equal(reload.state().graph.lineWidth,1.1)
  reload.state().resetGraph()
  assert.equal(load(reload.values.get(KEY)).state().graph.nodeScale,1.4)
})

test('所有长期筛选立即保存，页面重建/刷新可恢复，账号和服务地址隔离且不保存明文凭据',async()=>{
  const s=load(),credential='synthetic-credential-a'
  const a=await s.login(credential)
  s.state().setSpace('graph','liveOnly',false)
  s.state().setSpace('graph','hideSensitive',true)
  s.state().setSpace('facts','status','live')
  s.state().setSpace('facts','hideSensitive',true)
  s.state().setSpace('facts','categories',['food','music'])
  s.state().setSpace('ask','digests',9)
  s.state().setSpace('ask','redactSensitive',true)
  const raw=s.values.get(KEY)
  assert.ok(!raw.includes(credential))
  assert.ok(!raw.includes('activeScope'))
  const reload=load(raw)
  assert.equal(await reload.login(credential),a)
  assert.equal(reload.state().spaces[a].ask.digests,9)
  assert.equal(reload.state().spaces[a].facts.hideSensitive,true)
  assert.deepEqual(Array.from(reload.state().spaces[a].facts.categories),['food','music'])
  assert.equal(reload.state().spaces[a].facts.status,'live')
  assert.equal(reload.state().spaces[a].graph.liveOnly,false)
  assert.equal(reload.state().spaces[a].graph.hideSensitive,true)
  assert.equal(reload.state().spaces[a].ask.redactSensitive,true)
  const b=await reload.login('synthetic-credential-b')
  assert.notEqual(a,b)
  assert.equal(reload.state().spaces[b],undefined)
  reload.state().setSpace('ask','digests',3)
  await reload.login(credential)
  assert.equal(reload.state().spaces[a].ask.digests,9)
  assert.notEqual(await reload.exports.preferenceScopeFor(credential,'https://other.invalid',SPACE),a)
})

test('更换空间或账号立即切换偏好，退出后忽略空间修改',()=>{
  const s=load()
  const a=s.login('synthetic-owner')
  s.state().setSpace('facts','status','all')
  const b=s.login('synthetic-owner','b'.repeat(32))
  assert.notEqual(b,a)
  assert.equal(s.state().spaces[b],undefined)
  s.state().setSpace('ask','digests',8)
  assert.equal(s.state().spaces[a].facts.status,'all')
  assert.equal(s.state().spaces[b].ask.digests,8)
  assert.notEqual(s.login('synthetic-other-owner','b'.repeat(32)),b)
  s.login(null)
  s.state().setSpace('ask','digests',4)
  assert.equal(s.state().activeScope,null)
  assert.equal(s.state().spaces[b].ask.digests,8)
})

test('仅允许声明的偏好，缓存类型/范围异常或损坏时使用默认值',async()=>{
  const base=load(),scope=await base.login('synthetic-validation')
  const s=load({version:3,state:{
    graph:{nodeScale:999,lineWidth:0.7,showRelations:'true',enableRadial:true},
    spaces:{[scope]:{ask:{digests:99,redactSensitive:true},facts:{status:'invalid',topic:'Music',undeclared:'x'},query:'不应保存的搜索'},'raw-credential':{ask:{digests:4}}},
    apiKey:'must-not-restore',query:'must-not-restore',
  }})
  assert.equal(s.state().graph.nodeScale,1.4)
  assert.equal(s.state().graph.lineWidth,0.7)
  assert.equal(s.state().graph.showRelations,false)
  assert.equal(s.state().graph.enableRadial,undefined)
  assert.equal(s.state().spaces[scope].ask.digests,20)
  assert.equal(s.state().spaces[scope].ask.redactSensitive,true)
  assert.equal(s.state().spaces[scope].facts.status,'live')
  assert.deepEqual(Array.from(s.state().spaces[scope].facts.categories),[])
  s.flush()
  assert.ok(!s.values.get(KEY).includes('must-not-restore'))
  assert.ok(!s.values.get(KEY).includes('不应保存的搜索'))
  assert.equal(load('{bad json').state().graph.nodeScale,1.4)
  assert.equal(load({version:3,state:null}).state().graph.nodeScale,1.4)
  assert.equal(load({version:3,state:{spaces:null}}).state().graph.nodeScale,1.4)
})

test('旧版本保留全局图谱设置，清除旧空间筛选并回写',async()=>{
  const legacyScope=`space-${'a'.repeat(64)}`
  for(const version of [0,1,2]) {
    const legacy={graph:{nodeScale:1.6,showRelations:true},spaces:{[legacyScope]:{facts:{status:'all',hideSensitive:true},ask:{digests:9}}}}
    const s=load({version,state:legacy})
    assert.equal(s.state().graph.nodeScale,1.6,'保留全局图谱参数')
    assert.equal(s.state().graph.showRelations,true)
    assert.deepEqual(Object.keys(s.state().spaces),[],'旧版本不保留空间筛选')
    s.flush()
    assert.equal(savedVersion(s),3,'重置后回写当前版本')
    assert.ok(s.values.get(KEY).includes('"nodeScale":1.6'))
    assert.ok(!s.values.get(KEY).includes('"digests":9'))
  }
  assert.equal(load({version:50,state:{graph:{nodeScale:1.6}}}).state().graph.nodeScale,1.4)
})

test('旧版包含历史开关不再转换成三态筛选',async()=>{
  const base=load(),credential='synthetic-legacy-show-old',scope=await base.login(credential)
  for(const showOld of [true,false]) {
    const s=load({version:1,state:{spaces:{[scope]:{facts:{showOld,hideSensitive:true}}}}})
    await s.login(credential)
    assert.equal(s.state().spaces[scope],undefined,'旧版本空间偏好整份丢弃')
    s.flush()
    assert.equal(savedVersion(s),3)
    assert.ok(!s.values.get(KEY).includes('showOld'))
  }
  const current=load({version:3,state:{spaces:{[scope]:{facts:{showOld:true}}}}})
  await current.login(credential)
  assert.equal(current.state().spaces[scope].facts.status,'live','未声明字段回落到默认值')
  current.state().setSpace('facts','hideSensitive',true)
  current.flush()
  assert.ok(!savedState(current).spaces[scope].facts.showOld,'下次写入不带未声明字段')
})

test('旧版本重置后仍可写入并在刷新后恢复',async()=>{
  const base=load(),credential='synthetic-reset-writable',scope=await base.login(credential)
  const s=load({version:1,state:{spaces:{[scope]:{ask:{digests:9},facts:{status:'all'}}}}})
  await s.login(credential)
  assert.equal(s.state().spaces[scope],undefined)
  s.state().setSpace('ask','digests',8)
  s.state().setSpace('facts','status','superseded')
  const reloaded=load(s.values.get(KEY))
  await reloaded.login(credential)
  assert.equal(reloaded.state().spaces[scope].ask.digests,8)
  assert.equal(reloaded.state().spaces[scope].facts.status,'superseded')
  await reloaded.login('synthetic-reset-other')
  assert.equal(reloaded.state().spaces[reloaded.state().activeScope],undefined,'重置不破坏账号隔离')
})

test('问答摘要非法输入使用当前默认值并保持其他设置，有效输入正常保存',async()=>{
  const base=load(),credential='synthetic-chunk-minimum',scope=await base.login(credential)
  const s=load({version:3,state:{spaces:{[scope]:{ask:{digests:-1,redactSensitive:true},facts:{hideSensitive:true}}}}})
  await s.login(credential)
  assert.equal(s.state().spaces[scope].ask.digests,20)
  assert.equal(s.state().spaces[scope].ask.redactSensitive,true)
  assert.equal(s.state().spaces[scope].facts.hideSensitive,true)
  s.state().setSpace('ask','digests',51)
  assert.equal(savedState(s).spaces[scope].ask.digests,20)
  s.state().setSpace('ask','digests',previous=>previous-1)
  assert.equal(s.state().spaces[scope].ask.digests,19)
  s.state().setSpace('ask','digests',50)
  const reloaded=load(s.values.get(KEY))
  await reloaded.login(credential)
  assert.equal(reloaded.state().spaces[scope].ask.digests,50)
})

test('事实分类与三态筛选按空间持久化',async()=>{
  const base=load(),credential='synthetic-fact-filters',scope=await base.login(credential)
  for(const status of ['live','superseded','all']) {
    const s=load({version:3,state:{spaces:{[scope]:{facts:{status,hideSensitive:true}}}}})
    await s.login(credential)
    assert.equal(s.state().spaces[scope].facts.status,status)
    assert.equal(s.state().spaces[scope].facts.hideSensitive,true)
    s.state().setSpace('facts','status','superseded')
    s.state().setSpace('facts','categories',['technology'])
    const raw=s.values.get(KEY),reloaded=load(raw)
    await reloaded.login(credential)
    assert.equal(reloaded.state().spaces[scope].facts.status,'superseded')
    assert.deepEqual(Array.from(reloaded.state().spaces[scope].facts.categories),['technology'])
    assert.ok(!raw.includes('showOld'))
    await reloaded.login('synthetic-other-fact-filters')
    assert.equal(reloaded.state().spaces[reloaded.state().activeScope],undefined)
  }
  const invalid=load({version:3,state:{spaces:{[scope]:{facts:{status:'invalid',category:[],hideSensitive:false}}}}})
  assert.equal(invalid.state().spaces[scope].facts.status,'live')
  assert.deepEqual(Array.from(invalid.state().spaces[scope].facts.categories),[])
})

test('存储不可用时仍能修改内存中的偏好',async()=>{
  const s=load(undefined,{unavailable:true})
  const scope=await s.login('synthetic-unavailable')
  s.state().setSpace('ask','digests',10)
  s.state().setGraph({showRelations:true})
  assert.equal(s.state().spaces[scope].ask.digests,10)
  assert.equal(s.state().graph.showRelations,true)
})

test('偏好范围以相同的 UTF-8 SHA-256 算法生成编号',()=>{
  const s=load()
  const cases=[
    ['synthetic-ascii','http://synthetic.invalid'],
    ['synthetic-quoted-"key','https://synthetic.invalid/示例/🌱'],
    ['synthetic-long-'+ 'x'.repeat(1024),SERVER],
  ]
  for(const [owner,server] of cases) {
    const expected='space-'+createHash('sha256').update(JSON.stringify([server,owner,SPACE]),'utf8').digest('hex')
    assert.equal(s.exports.preferenceScopeFor(owner,server,SPACE),expected)
  }
})

test('快速连续切换用最新状态计算；问答数值校验，不持久化会话/结果/草稿',async()=>{
  const s=load(),scope=await s.login('synthetic-updates')
  s.state().setSpace('graph','liveOnly',previous=>!previous)
  s.state().setSpace('graph','liveOnly',previous=>!previous)
  assert.equal(s.state().spaces[scope].graph.liveOnly,true)
  s.state().setSpace('ask','digests',1.5)
  assert.equal(s.state().spaces[scope].ask.digests,20)
  assert.deepEqual(Object.keys(savedState(s)).sort(),['graph','spaces'])
  assert.deepEqual(Object.keys(savedState(s).spaces[scope]).sort(),['ask','facts','graph'])
})
