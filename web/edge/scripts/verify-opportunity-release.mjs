/** Verify the two real published views against independently retained publisher receipts.
 * VIEW_PASSWORD comes only from the execution environment. Never print private response bodies.
 * node web/edge/scripts/verify-opportunity-release.mjs JP_GENERATION JP_ASSESSMENT US_GENERATION US_ASSESSMENT
 * node web/edge/scripts/verify-opportunity-release.mjs JP GENERATION ASSESSMENT|--empty  (or US)
 */
import { createHash } from 'node:crypto'

const origin = 'https://baibai-loop.koumatsumoto.workers.dev'
const digest = /^[0-9a-f]{64}$/

// The publisher's encode_json sorts object keys and leaves arrays ordered. Financial values
// are decimal strings, not JavaScript floating-point numbers.
function canonical(value) {
  if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']'
  if (value !== null && typeof value === 'object') return '{' + Object.keys(value).sort()
    .map(key => JSON.stringify(key) + ':' + canonical(value[key])).join(',') + '}'
  return JSON.stringify(value)
}

export async function verifyRelease(args, password, request = fetch) {
  const singleMarket = args.length === 3 && ['JP', 'US'].includes(args[0])
  const markets = singleMarket ? [args[0]] : ['JP', 'US']
  const hashes = singleMarket ? args.slice(1) : args
  const expectEmpty = singleMarket && hashes[1] === '--empty'
  const receipts = expectEmpty ? [hashes[0]] : hashes
  if (!password || hashes.length !== markets.length * 2 || !receipts.every(s => typeof s === 'string' && digest.test(s))) {
    throw new Error('Supply VIEW_PASSWORD and independent receipts: JP or US followed by its generation hash and assessment hash or --empty; or all four JP then US hashes.')
  }
  async function read(market, headers) {
    const url = origin + '/api/opportunities/' + market.toLowerCase()
    try {
      return await request(url, { headers, redirect: 'error', signal: AbortSignal.timeout(30_000) })
    } catch {
      throw new Error(market + ': Worker request failed')
    }
  }
  // Probe every requested market before sending the credential to any of them.
  await Promise.all(markets.map(async market => {
    const denied = await read(market, {})
    if (denied.status !== 401) throw new Error(market + ': expected authentication to be required')
  }))
  return Promise.all(markets.map(async (market, index) => {
    const [expectedGeneration, expectedAssessment] = hashes.slice(index * 2, index * 2 + 2)
    const response = await read(market, { Authorization: 'Bearer ' + password })
    if (response.status !== 200) throw new Error(market + ': expected published Worker JSON (HTTP ' + response.status + ')')
    let view, bodyHash
    try {
      const body = new Uint8Array(await response.arrayBuffer())
      view = JSON.parse(new TextDecoder().decode(body))
      bodyHash = createHash('sha256').update(body).digest('hex')
    } catch { throw new Error(market + ': unreadable Worker JSON') }
    if (!view || view.schema_version !== 1 || view.market !== market
      || view.status !== (expectEmpty ? 'empty' : 'ready') || !Array.isArray(view.items)
      || (expectEmpty ? view.items.length !== 0 : !view.items.length)) {
      const expected = expectEmpty ? 'a published empty' : 'a nonempty reviewed'
      throw new Error(market + ': expected ' + expected + ' market edition')
    }
    const { generation, published_at: stamp, ...content } = view
    if (typeof stamp !== 'string' || !/(?:Z|[+-]\d\d:\d\d)$/.test(stamp) || !Number.isFinite(Date.parse(stamp))
      || generation !== expectedGeneration || createHash('sha256').update(canonical(content)).digest('hex') !== expectedGeneration) {
      throw new Error(market + ': published content does not match the expected generation')
    }
    if (expectEmpty) return { market, status: 'empty', count: 0, generation, body_sha256: bodyHash }
    const ids = view.items.map(item => item?.assessment_id)
    if (!ids.every(id => typeof id === 'string' && digest.test(id)) || new Set(ids).size !== ids.length
      || !ids.includes(expectedAssessment)) throw new Error(market + ': expected reviewed assessment not verified')
    return { market, count: ids.length, generation, assessment_id: expectedAssessment, body_sha256: bodyHash }
  }))
}

if (import.meta.main) {
  try {
    for (const receipt of await verifyRelease(process.argv.slice(2), process.env.VIEW_PASSWORD))
      console.log(JSON.stringify(receipt))
  } catch (error) {
    console.error(error.message)
    process.exitCode = 1
  }
}
