/** Verify the two real published views against independently retained publisher receipts.
 * VIEW_PASSWORD comes only from the execution environment. Never print private response bodies.
 * node web/edge/scripts/verify-opportunity-release.mjs JP_GENERATION JP_ASSESSMENT US_GENERATION US_ASSESSMENT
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
  if (!password || args.length !== 4 || !args.every(s => typeof s === 'string' && digest.test(s))) {
    throw new Error('Supply VIEW_PASSWORD and the independently saved JP generation, JP assessment, US generation, US assessment hashes.')
  }
  const receipts = []
  for (const [index, market] of ['JP', 'US'].entries()) {
    const [expectedGeneration, expectedAssessment] = args.slice(index * 2, index * 2 + 2)
    const url = origin + '/api/opportunities/' + market.toLowerCase()
    async function read(headers) {
      try {
        return await request(url, { headers, redirect: 'error', signal: AbortSignal.timeout(30_000) })
      } catch {
        throw new Error(market + ': Worker request failed')
      }
    }
    const denied = await read({})
    if (denied.status !== 401) throw new Error(market + ': expected authentication to be required')
    const response = await read({ Authorization: 'Bearer ' + password })
    if (response.status !== 200) throw new Error(market + ': expected published Worker JSON (HTTP ' + response.status + ')')
    let view
    try { view = await response.json() } catch { throw new Error(market + ': unreadable Worker JSON') }
    if (!view || view.schema_version !== 1 || view.market !== market || view.status !== 'ready'
      || !Array.isArray(view.items) || !view.items.length) {
      throw new Error(market + ': expected a nonempty reviewed market edition')
    }
    const { generation, published_at: stamp, ...content } = view
    if (typeof stamp !== 'string' || !/(?:Z|[+-]\d\d:\d\d)$/.test(stamp) || !Number.isFinite(Date.parse(stamp))
      || generation !== expectedGeneration || createHash('sha256').update(canonical(content)).digest('hex') !== expectedGeneration) {
      throw new Error(market + ': published content does not match the expected generation')
    }
    const ids = view.items.map(item => item?.assessment_id)
    if (!ids.every(id => typeof id === 'string' && digest.test(id)) || new Set(ids).size !== ids.length
      || !ids.includes(expectedAssessment)) throw new Error(market + ': expected reviewed assessment not verified')
    receipts.push({ market, count: ids.length, generation, assessment_id: expectedAssessment })
  }
  return receipts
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
