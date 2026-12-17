/** Verify the two real published views against independently retained publisher receipts.
 * VIEW_PASSWORD comes only from the execution environment. Never print private response bodies.
 * node jobs/scripts/verify-opportunity-release.mjs JP_GENERATION JP_ASSESSMENT US_GENERATION US_ASSESSMENT
 * node jobs/scripts/verify-opportunity-release.mjs JP GENERATION ASSESSMENT|--empty [--expected-ids-file FILE]  (or US)
 */
import { createHash } from 'node:crypto'
import { readFile } from 'node:fs/promises'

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

function validPublishedAt(value) {
  if (typeof value !== 'string' || !/^T.*(?:Z|[+-]\d\d:\d\d)$/.test(value.slice(10))
    || !Number.isFinite(Date.parse(value))) return false
  // Date.parse normalizes dates such as February 30; the frontend rejects them.
  const day = value.slice(0, 10)
  if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) return false
  const midnight = Date.parse(day)
  return Number.isFinite(midnight) && new Date(midnight).toISOString().slice(0, 10) === day
}

async function readExpectedIds(path) {
  try {
    const ids = JSON.parse(await readFile(path, 'utf8'))
    if (Array.isArray(ids) && ids.every(id => typeof id === 'string' && digest.test(id))) {
      const unique = new Set(ids)
      if (unique.size === ids.length) return unique
    }
  } catch {
    // Do not include private file paths or contents in operator errors.
  }
  throw new Error('Expected assessment IDs file must be a readable JSON array of unique assessment hashes.')
}

export async function verifyRelease(args, password, request = fetch) {
  const singleMarket = [3, 5].includes(args.length) && ['JP', 'US'].includes(args[0])
  const exactMembership = singleMarket && args.length === 5
  const markets = singleMarket ? [args[0]] : ['JP', 'US']
  const hashes = singleMarket ? args.slice(1, 3) : args
  const expectEmpty = singleMarket && hashes[1] === '--empty'
  const receipts = expectEmpty ? [hashes[0]] : hashes
  if (!password || hashes.length !== markets.length * 2 || !receipts.every(s => typeof s === 'string' && digest.test(s))
    || (exactMembership && (args[3] !== '--expected-ids-file' || !args[4]))) {
    throw new Error('Supply VIEW_PASSWORD and independent receipts: JP or US followed by its generation hash and assessment hash or --empty (optionally --expected-ids-file FILE); or all four JP then US hashes.')
  }
  const expectedIds = exactMembership ? await readExpectedIds(args[4]) : null
  if (expectedIds && (expectEmpty ? expectedIds.size !== 0 : !expectedIds.has(hashes[1]))) {
    throw new Error('Expected assessment IDs must be empty for --empty or contain the requested assessment hash.')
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
    if (!validPublishedAt(stamp)
      || generation !== expectedGeneration || createHash('sha256').update(canonical(content)).digest('hex') !== expectedGeneration) {
      throw new Error(market + ': published content does not match the expected generation')
    }
    if (expectEmpty) return { market, status: 'empty', count: 0, generation, body_sha256: bodyHash }
    const ids = view.items.map(item => item?.assessment_id)
    if (!ids.every(id => typeof id === 'string' && digest.test(id)) || new Set(ids).size !== ids.length
      || !ids.includes(expectedAssessment)) throw new Error(market + ': expected reviewed assessment not verified')
    if (expectedIds && (ids.length !== expectedIds.size || ids.some(id => !expectedIds.has(id)))) {
      throw new Error(market + ': published assessment IDs do not match the expected set')
    }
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
