import assert from 'node:assert/strict'
import test from 'node:test'
import { createHash } from 'node:crypto'
import { mkdtemp, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { verifyRelease } from './verify-opportunity-release.mjs'

// Digests of these two synthetic editions from the Jobs publisher's _version/encode_json.
// Input keys deliberately aren't ordered; the UTC publication clock isn't part of content identity.
const gens = ['49875d567edc926a58c56e8ffbfca24704be2c41cd91fa0226d44c12d948c275', '7af766824d5fdc6f981d4501056d0f6ea74ec6023360268110072b28d63f2a1c']
const ids = ['a'.repeat(64), 'b'.repeat(64)]
const jpArgs = ['JP', gens[0], ids[0]]
const usArgs = ['US', gens[1], ids[1]]
const fixturePassword = 'only-a-test'
const fixtureView = i => ({ generation: gens[i], published_at: '2026-12-09T22:00:00Z', status: 'ready', schema_version: 1,
      items: [{ rationale: '見直しの根拠', quote_price: '80.125', assessment_id: ids[i], quote_date: '2026-12-09',
        evidence: [{ public_url: null, label: '一次資料' }] }], market: ['JP', 'US'][i] })
const hashBody = bytes => createHash('sha256').update(bytes).digest('hex')
function assertReceipt(receipt, expected) {
  const { verified_at, ...fixed } = receipt
  assert.match(verified_at, /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$/)
  assert.ok(Date.parse(verified_at) <= Date.now())
  assert.deepEqual(fixed, expected)
}
function serve(change = () => {}, status = 200, anonymous = 401) {
  return async (url, options) => {
    assert.equal(options.redirect, 'error')
    assert.ok(options.signal instanceof AbortSignal)
    const i = url === 'https://baibai-loop.koumatsumoto.workers.dev/api/opportunities/jp' ? 0 : 1
    if (i === 1) assert.equal(url, 'https://baibai-loop.koumatsumoto.workers.dev/api/opportunities/us')
    if (!options.headers.Authorization) return new Response(null, { status: anonymous })
    assert.equal(options.headers.Authorization, 'Bearer ' + fixturePassword)
    const body = fixtureView(i)
    if (i === 1) change(body)
    return Response.json(body, { status })
  }
}
test('does not send credentials if the requested market allows anonymous access', async () => {
  for (const args of [jpArgs, usArgs]) {
    const calls = []
    await assert.rejects(verifyRelease(args, fixturePassword, async (url, { headers }) => {
      calls.push(!!headers.Authorization)
      assert.ok(url.endsWith('/' + args[0].toLowerCase()))
      return new Response(null, { status: 200 })
    }), /expected authentication to be required/)
    assert.deepEqual(calls, [false])
  }
})
test('a nonempty 200 or a credible-looking generation in the body is not proof', async () => {
  for (const change of [v => { v.items[0].quote_price = '80.124' }, v => { v.generation = gens[0] },
    v => { v.market = 'JP' }, v => { v.items = [] }, v => { v.status = 'empty' }]) {
    await assert.rejects(verifyRelease(usArgs, fixturePassword, serve(change)), /US:/)
  }
  await assert.rejects(verifyRelease(['US', gens[1], ids[0]], fixturePassword, serve()), /US: expected reviewed assessment/)
})
test('unpublished, unauthorized, unprotected and interrupted calls cannot pass', async () => {
  for (const status of [401, 404, 500]) await assert.rejects(verifyRelease(jpArgs, fixturePassword, serve(undefined, status)), /expected published/)
  await assert.rejects(verifyRelease(jpArgs, fixturePassword, serve(undefined, 200, 200)), /authentication to be required/)
  await assert.rejects(verifyRelease(jpArgs, fixturePassword, () => { throw Error('private body or credential') }),
    err => !err.message.includes('private') && err.message === 'JP: Worker request failed')
  for (const [args, pass] of [[jpArgs.slice(0, 2), fixturePassword], [jpArgs, ''],
    [[gens[0], ids[0], gens[1], ids[1]], fixturePassword]]) {
    await assert.rejects(verifyRelease(args, pass, () => assert.fail('request not permitted')), /Supply VIEW_PASSWORD/)
  }
})

test('an independently published market is verified without requesting the other market', async () => {
  for (const [i, market] of ['JP', 'US'].entries()) {
    const calls = []
    const onlyMarket = async (url, options) => {
      calls.push(url)
      assert.equal(url, 'https://baibai-loop.koumatsumoto.workers.dev/api/opportunities/' + market.toLowerCase())
      return serve()(url, options)
    }
    assertReceipt(await verifyRelease([market, gens[i], ids[i]], fixturePassword, onlyMarket),
      { market, count: 1, generation: gens[i], assessment_id: ids[i], body_sha256: hashBody(JSON.stringify(fixtureView(i))),
        collection_published_at: fixtureView(i).published_at })
    assert.equal(calls.length, 2) // anonymous probe and authenticated readback
  }
  await assert.rejects(verifyRelease(['US', gens[1], ids[0]], fixturePassword, serve()), /US: expected reviewed assessment/)
  await assert.rejects(verifyRelease(['XX', gens[0], ids[0]], fixturePassword, () => assert.fail('unexpected call')), /Supply VIEW_PASSWORD/)
})

test('the same authenticated response hashes the exact bytes, including publication time', async () => {
  const [market, hash, id] = ['JP', gens[0], ids[0]]
  const base = fixtureView(0)
  const sameGenerationLaterStamp = { ...base, published_at: '2026-12-09T22:01:00Z' }
  const expectedR2Bytes = JSON.stringify(base)
  for (const view of [base, sameGenerationLaterStamp]) {
    const bytes = JSON.stringify(view)
    const calls = []
    let bodyReadAt
    const receipt = await verifyRelease([market, hash, id], fixturePassword, (_url, { headers }) => {
      const authenticated = !!headers.Authorization
      calls.push(authenticated)
      return authenticated ? {
        status: 200,
        async arrayBuffer() {
          const body = await new Response(bytes).arrayBuffer()
          bodyReadAt = Date.now()
          return body
        },
      } : new Response(null, { status: 401 })
    })
    assert.deepEqual(calls, [false, true])
    assert.equal(receipt.generation, hash)
    assert.equal(receipt.body_sha256, hashBody(bytes))
    assert.equal(receipt.body_sha256 === hashBody(expectedR2Bytes), view === base)
    assert.equal(receipt.collection_published_at, view.published_at)
    assert.ok(Date.parse(receipt.verified_at) >= bodyReadAt)
    assert.ok(Date.parse(receipt.verified_at) <= Date.now())
    assert.notEqual(receipt.verified_at, view.published_at)
    assert.ok(!('expected_ids_sha256' in receipt))
  }
})
test('an authenticated 200 HTML or truncated JSON cannot produce a body receipt', async () => {
  for (const value of ['<html></html>', '{']) {
    await assert.rejects(verifyRelease(['JP', gens[0], ids[0]], fixturePassword, (_url, { headers }) =>
      headers.Authorization ? new Response(value) : new Response(null, { status: 401 })),
    /JP: unreadable Worker JSON/)
  }
})

test('the publication stamp must have a real calendar day and a zoned time', async () => {
  const args = ['JP', gens[0], ids[0]]
  const readStamp = published_at => verifyRelease(args, fixturePassword, (_url, { headers }) =>
    headers.Authorization ? Response.json({ ...fixtureView(0), published_at }) : new Response(null, { status: 401 }))
  for (const stamp of ['2026-12-17T19:07:54.913803+00:00', '2024-02-29T23:30:00+09:00']) {
    const receipt = await readStamp(stamp)
    assert.equal(receipt.generation, gens[0])
    assert.equal(receipt.collection_published_at, stamp)
  }
  for (const stamp of ['2026-02-30T15:30:00+00:00', '2026-12-17 21:07Z', '2026-12-17T21:07:00',
    '+010000-01T23:00Z']) {
    await assert.rejects(readStamp(stamp), /JP: published content does not match the expected generation/)
  }
})

test('only explicit --empty can confirm a published zero-item edition', async () => {
  // SHA-256 of the publisher's {"items":[],"market":"US","schema_version":1,"status":"empty"}.
  const generation = '5cdaf2a82b494e9ba585a6050c3bf29b2d3ac9e5faaf247eaaa7fc6f2d48997c'
  const empty = { ...fixtureView(1), status: 'empty', items: [], generation }
  const args = ['US', generation, '--empty']
  const calls = []
  const receipt = await verifyRelease(args, fixturePassword, (url, options) => {
    calls.push([url, !!options.headers.Authorization])
    return serve(view => Object.assign(view, empty))(url, options)
  })
  const url = 'https://baibai-loop.koumatsumoto.workers.dev/api/opportunities/us'
  assert.deepEqual(calls, [[url, false], [url, true]])
  assertReceipt(receipt, {
    market: 'US', status: 'empty', count: 0, generation, body_sha256: hashBody(JSON.stringify(empty)),
    collection_published_at: empty.published_at,
  })
  await assert.rejects(verifyRelease(['US', generation, ids[1]], fixturePassword,
    serve(view => Object.assign(view, empty))), /nonempty reviewed/)

  await assert.rejects(verifyRelease(['US', gens[1], '--empty'], fixturePassword,
    serve(view => Object.assign(view, empty))), /expected generation/)
  for (const status of [404, 500]) {
    await assert.rejects(verifyRelease(args, fixturePassword, serve(undefined, status)), /expected published/)
  }
  for (const patch of [{ status: 'ready' }, { items: fixtureView(1).items }, { market: 'JP' }]) {
    await assert.rejects(verifyRelease(args, fixturePassword,
      serve(view => Object.assign(view, empty, patch))), /published empty/)
  }
  for (const patch of [{ generation: gens[1] }, { unexpected: true }, { published_at: null }]) {
    await assert.rejects(verifyRelease(args, fixturePassword,
      serve(view => Object.assign(view, empty, patch))), /expected generation/)
  }
})

async function expectedIdsPath(t) {
  const dir = await mkdtemp(join(tmpdir(), 'verify-opportunity-'))
  t.after(() => rm(dir, { recursive: true, force: true }))
  return join(dir, 'ids.json')
}

function serveMembership(ids) {
  const content = {
    items: ids.map(assessment_id => ({ assessment_id })),
    market: 'JP',
    schema_version: 1,
    status: ids.length ? 'ready' : 'empty',
  }
  const generation = hashBody(JSON.stringify(content))
  const bytes = JSON.stringify({ ...content, generation, published_at: '2026-12-17T12:30:00Z' })
  return {
    generation,
    bytes,
    request: async (url, { headers }) => {
      assert.equal(url, 'https://baibai-loop.koumatsumoto.workers.dev/api/opportunities/jp')
      if (!headers.Authorization) return new Response(null, { status: 401 })
      assert.equal(headers.Authorization, 'Bearer ' + fixturePassword)
      return new Response(bytes)
    },
  }
}

test('optional independent expected set accepts order changes but rejects extra, missing, and replaced peer assessments', async t => {
  const file = await expectedIdsPath(t)
  const [kept, updated] = ids
  const unrelated = 'c'.repeat(64)
  const run = (received, exact) => {
    const { request, generation } = serveMembership(received)
    return verifyRelease(['JP', generation, updated, ...(exact ? ['--expected-ids-file', file] : [])],
      fixturePassword, request)
  }
  const accepted = serveMembership([kept, updated])
  for (const [prefix, fixtureIds] of [['', [updated, kept]], ['\uFEFF', [kept, updated]]]) {
    await writeFile(file, prefix + JSON.stringify(fixtureIds))
    const requests = []
    const request = (url, options) => {
      requests.push(Boolean(options.headers.Authorization))
      return accepted.request(url, options)
    }
    const args = ['JP', accepted.generation, updated, '--expected-ids-file', file]
    assertReceipt(await verifyRelease(args, fixturePassword, request), {
      market: 'JP', count: 2, generation: accepted.generation, assessment_id: updated, body_sha256: hashBody(accepted.bytes),
      collection_published_at: JSON.parse(accepted.bytes).published_at,
      expected_ids_sha256: hashBody(JSON.stringify([kept, updated].sort())),
    })
    assert.deepEqual(requests, [false, true])
  }
  for (const received of [[kept, updated, unrelated], [updated], [unrelated, updated]]) {
    assert.equal((await run(received, false)).count, received.length)
    await assert.rejects(run(received, true), /JP: published assessment IDs do not match the expected set/)
  }
})

test('malformed or contradictory independent expected sets fail before any request and do not reveal the file', async t => {
  const file = await expectedIdsPath(t)
  const args = ['JP', gens[0], ids[0], '--expected-ids-file', file]
  const noRequest = () => assert.fail('unexpected Worker request')
  const invalidFile = err => /must be a readable JSON array/.test(err.message)
    && !err.message.includes(file) && !err.message.includes('private content')
  await assert.rejects(verifyRelease(args, fixturePassword, noRequest), invalidFile)
  for (const body of ['private content', JSON.stringify({ ids }), JSON.stringify([0]),
    JSON.stringify([ids[0], ids[0]]), JSON.stringify([ids[0].toUpperCase()]),
    '\uFEFF' + JSON.stringify([ids[0], ids[0]]),
    '\uFEFF\uFEFF' + JSON.stringify([ids[0]]),
    Buffer.concat([Buffer.from([0xff]), Buffer.from(JSON.stringify([ids[0]]))])]) {
    await writeFile(file, body)
    await assert.rejects(verifyRelease(args, fixturePassword, noRequest), invalidFile)
  }
  await writeFile(file, JSON.stringify([ids[1]]))
  await assert.rejects(verifyRelease(args, fixturePassword, noRequest), /contain the requested assessment hash/)
  await assert.rejects(verifyRelease(['JP', gens[0], ids[0], '--expected-ids-file', ''],
    fixturePassword, noRequest), /Supply VIEW_PASSWORD/)
})

test('an exact empty release requires an independently supplied empty list and the genuine published zero-item view', async t => {
  const file = await expectedIdsPath(t)
  const { generation, request, bytes } = serveMembership([])
  const args = ['JP', generation, '--empty', '--expected-ids-file', file]
  await writeFile(file, JSON.stringify(ids))
  await assert.rejects(verifyRelease(args, fixturePassword, () => assert.fail('unexpected Worker request')),
    /must be empty for --empty/)
  await writeFile(file, '[]')
  assertReceipt(await verifyRelease(args, fixturePassword, request), {
    market: 'JP', status: 'empty', count: 0, generation, body_sha256: hashBody(bytes),
    collection_published_at: JSON.parse(bytes).published_at, expected_ids_sha256: hashBody('[]'),
  })
})
