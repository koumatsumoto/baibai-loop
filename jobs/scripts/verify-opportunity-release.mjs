/** Verify one published market against independently retained publisher receipts.
 * VIEW_PASSWORD comes only from the execution environment. Never print private response bodies.
 * node jobs/scripts/verify-opportunity-release.mjs JP GENERATION ASSESSMENT|--empty [--expected-ids-file FILE]  (or US)
 */
import { createHash } from 'node:crypto'
import { readFile } from 'node:fs/promises'

const origin = 'https://baibai-loop.koumatsumoto.workers.dev'
const isDigest = value => typeof value === 'string' && /^[0-9a-f]{64}$/.test(value)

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
    const ids = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(await readFile(path)))
    if (Array.isArray(ids) && ids.every(isDigest)) {
      const unique = new Set(ids)
      if (unique.size === ids.length) return unique
    }
  } catch {
    // Do not include private file paths or contents in operator errors.
  }
  throw new Error('Expected assessment IDs file must be a readable JSON array of unique assessment hashes.')
}

export async function verifyRelease(args, password, request = fetch) {
  const [market, expectedGeneration, expectedAssessment, idsFlag, idsPath] = args
  const exactMembership = args.length === 5
  const expectEmpty = expectedAssessment === '--empty'
  if (!password || !['JP', 'US'].includes(market) || (args.length !== 3 && !exactMembership)
    || !isDigest(expectedGeneration) || (!expectEmpty && !isDigest(expectedAssessment))
    || (exactMembership && (idsFlag !== '--expected-ids-file' || !idsPath))) {
    throw new Error('Supply VIEW_PASSWORD and independent receipts: JP or US followed by its generation hash and assessment hash or --empty (optionally --expected-ids-file FILE).')
  }
  const expectedIds = exactMembership ? await readExpectedIds(idsPath) : null
  if (expectedIds && (expectEmpty ? expectedIds.size !== 0 : !expectedIds.has(expectedAssessment))) {
    throw new Error('Expected assessment IDs must be empty for --empty or contain the requested assessment hash.')
  }
  async function read(headers) {
    const url = origin + '/api/opportunities/' + market.toLowerCase()
    try {
      return await request(url, { headers, redirect: 'error', signal: AbortSignal.timeout(30_000) })
    } catch {
      throw new Error(market + ': Worker request failed')
    }
  }
  // Confirm this market is protected before sending its credential.
  const denied = await read({})
  if (denied.status !== 401) throw new Error(market + ': expected authentication to be required')
  const response = await read({ Authorization: 'Bearer ' + password })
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
  // The collection's write clock is neither the time of this observation nor
  // the first publication time of each assessment. Only a successful check
  // yields an observation receipt; unchanged editions keep their original clock.
  const receipt = fields => ({
    ...fields,
    collection_published_at: stamp,
    ...(expectedIds ? {
      expected_ids_sha256: createHash('sha256').update(canonical([...expectedIds].sort())).digest('hex'),
    } : {}),
    verified_at: new Date().toISOString(),
  })
  if (expectEmpty) return receipt({ market, status: 'empty', count: 0, generation, body_sha256: bodyHash })
  const ids = view.items.map(item => item?.assessment_id)
  if (!ids.every(isDigest) || new Set(ids).size !== ids.length
    || !ids.includes(expectedAssessment)) throw new Error(market + ': expected reviewed assessment not verified')
  if (expectedIds && (ids.length !== expectedIds.size || ids.some(id => !expectedIds.has(id)))) {
    throw new Error(market + ': published assessment IDs do not match the expected set')
  }
  return receipt({ market, count: ids.length, generation, assessment_id: expectedAssessment, body_sha256: bodyHash })
}

if (import.meta.main) {
  try {
    const receipt = await verifyRelease(process.argv.slice(2), process.env.VIEW_PASSWORD)
    console.log(JSON.stringify(receipt))
  } catch (error) {
    console.error(error.message)
    process.exitCode = 1
  }
}
