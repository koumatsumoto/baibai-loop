// One isolated run on the runner's bundled Chrome. No production credentials or API.
import assert from 'node:assert/strict'
import { spawn, spawnSync } from 'node:child_process'
import { createReadStream } from 'node:fs'
import { stat } from 'node:fs/promises'
import { createServer } from 'node:http'
import { extname, resolve, sep } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'

const bind = server => new Promise(resolvePort => server.listen(0, '127.0.0.1', () => resolvePort(server.address().port)))
const wait = async (read, description) => {
  const deadline = Date.now() + 12000
  while (Date.now() < deadline) {
    const result = await read()
    if (result) return result
    await delay(100)
  }
  throw Error('Timed out: ' + description)
}
const driver = process.env.CHROMEWEBDRIVER ? resolve(process.env.CHROMEWEBDRIVER, 'chromedriver') : 'chromedriver'
const available = spawnSync(driver, ['--version'], {encoding: 'utf8'})
assert.equal(available.status, 0, 'The installed ChromeDriver is required; not a browser pass without it')
console.log(available.stdout.trim())
const allocator = createServer()
const driverPort = await bind(allocator)
await new Promise(done => allocator.close(done))
const driverProcess = spawn(driver, ['--port=' + driverPort], {stdio: 'inherit'})
const base = 'http://127.0.0.1:' + driverPort
const request = async (method, route, body) => {
  const response = await fetch(base + route, {method, headers: {'Content-Type': 'application/json'}, body: body === undefined ? undefined : JSON.stringify(body)})
  const { value } = await response.json()
  if (!response.ok) throw Error(method + ' ' + route + ': ' + (value.message || response.status))
  return value
}

const dist = resolve('dist')
const assetTypes = {'.js':'text/javascript','.css':'text/css','.html':'text/html','.svg':'image/svg+xml','.woff2':'font/woff2','.webmanifest':'application/manifest+json'}
const password = 'synthetic-test-only'
const routes = []
let usMode = 'ready'
function oneMarket(market) {
  const jp = market === 'JP'
  const item = {
    assessment_id: jp ? 'jp-demo' : 'us-demo', market, ticker: jp ? 'JP-DEMO' : 'US-DEMO', share_class: jp ? '普通株式' : 'Class A',
    currency: jp ? 'JPY' : 'USD', as_of:'2026-12-09', quote_date:'2026-12-08', quote_price:jp ? '80.00' : '10.50', horizon_end:'2027-12-09',
    conclusion:'undetermined', rationale:'比較の理由', countercase:'逆に利益が減る場合', revisit_when:'次の四半期開示',
    evidence:[], current_value_per_share:jp?'100':null, value_discount:jp?'0.20':null, value_upside:jp?'0.25':null, expected_return:jp?null:'0',
    scenarios:jp?[{label:'原価上昇',terminal_value:'72',distributions:'0',profit_per_share:'-8',return_fraction:'-0.1'}]:[],
  }
  const items = !jp && usMode === 'empty' ? [] : [item]
  return {schema_version:1,market,generation:'d'.repeat(64),published_at:'2026-12-09T12:00:00Z',status:items.length?'ready':'empty',items}
}
const fixture = createServer(async(req,res) => {
  const p = new URL(req.url,'http://localhost').pathname
  if (p.startsWith('/api/')) {
    routes.push(p)
    if(req.headers.authorization !== 'Bearer '+password) {res.writeHead(401).end();return}
    if(!['/api/opportunities/jp','/api/opportunities/us'].includes(p)){res.writeHead(503).end();return}
    if(p.endsWith('/us') && (usMode === 'unpublished' || usMode === 'failed')){res.writeHead(usMode === 'unpublished'?404:503).end(); return}
    res.writeHead(200,{'Content-Type':'application/json','Cache-Control':'no-store'}).end(JSON.stringify(oneMarket(p.endsWith('/jp')?'JP':'US')));return
  }
  let file=resolve(dist,'.'+p)
  if(file!==dist && !file.startsWith(dist+sep)){res.writeHead(404).end();return}
  if(!(await stat(file).catch(()=>null))?.isFile()) file=resolve(dist,'index.html')
  res.writeHead(200,{'Content-Type':assetTypes[extname(file)]||'application/octet-stream'});createReadStream(file).pipe(res)
})
let session
try {
  const port=await bind(fixture)
  await wait(()=>fetch(base+'/status').then(r=>r.ok).catch(()=>false), 'ChromeDriver startup')
  const created=await request('POST','/session',{capabilities:{alwaysMatch:{browserName:'chrome','goog:chromeOptions':{args:['--headless','--disable-background-networking','--disable-dev-shm-usage','--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost','--no-first-run']}}}})
  session='/session/'+created.sessionId
  console.log('Browser:', created.capabilities.browserName, created.capabilities.browserVersion)
  const action=(method,route,body)=>request(method,session+route,body)
  const by=selector=>action('POST','/element',{using:'css selector',value:selector}).then(v=>Object.values(v)[0])
  const see=selector=>wait(()=>by(selector).catch(()=>false),selector)
  const click=async selector=>action('POST','/element/'+await see(selector)+'/click',{})
  const content=()=>action('GET','/element/'+body+'/text')
  const text=needle=>wait(async()=>(await content()).includes(needle), needle)
  await action('POST','/url',{url:'http://127.0.0.1:'+port+'/'})
  const body=await see('body')
  const login=await see('#view-password')
  await action('POST','/element/'+login+'/value',{text:password});await click('button[type=submit]')
  await text('JP-DEMO');assert.match(await action('GET','/url'),/\/opportunities\/jp$/)
  await text('80.00 JPY');await text('原価上昇：-8 JPY');await text('現在価値に対する割安度 20%')
  assert.doesNotMatch(await content(),/期待収益率|買付株数|現金残高|発注指値/)
  await click('a[href*="assessment=jp-demo"]');await text('逆に利益が減る場合');await text('25%')
  await click('nav[aria-label="割安評価の市場"] a[href="/opportunities/us"]');await text('US-DEMO')
  await text('10.50 USD');await text('期待収益率 0%');assert.doesNotMatch(await content(),/JP-DEMO|JPY|原価上昇/)
  for (const [mode,label] of [['empty','公開された評価は0件'],['unpublished','まだ公開されていません'],['failed','評価を読み取れませんでした']]) {
    usMode=mode;await action('POST','/refresh',{});await wait(async()=>{const id=await by('body').catch(()=>null);return id && (await action('GET','/element/'+id+'/text')).includes(label)},mode)
  }
  assert(routes.every(r=>r==='/api/opportunities/jp'||r==='/api/opportunities/us'),JSON.stringify(routes))
  console.log('PASS: real isolated desktop Chrome, ordinary login, JP list/detail/scenario, US switch/expected zero, empty/unpublished/failure, no portfolio/order reads.')
} finally {
  if(session) await request('DELETE',session).catch(()=>{})
  driverProcess.kill();fixture.closeAllConnections();if(fixture.listening)await new Promise(done=>fixture.close(done))
}
