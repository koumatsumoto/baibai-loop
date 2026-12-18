import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'

const engine = process.platform === 'win32'
  ? join('.venv', 'Scripts', 'baibai-engine.exe') : join('.venv', 'bin', 'baibai-engine')

test('opportunity save rejects an unfinished review before opening its database', t => {
  const dir = mkdtempSync(join(tmpdir(), 'opportunity-save-'))
  t.after(() => rmSync(dir, { recursive: true, force: true }))
  const assessment = join(dir, 'assessment.json')
  const review = join(dir, 'review.json')
  const db = join(dir, 'reviewed.sqlite')
  const absent = join(dir, 'not-created.sqlite')
  const now = Date.now()
  const stamp = ms => new Date(ms).toISOString()
  const utcDay = ms => stamp(ms).slice(0, 10)
  const zoned = (ms, hours, suffix) => stamp(ms + hours * 3_600_000).replace('Z', suffix)
  const draft = {
    market: 'US', ticker: 'EX.A', share_class: 'class-a', currency: 'USD',
    as_of: utcDay(now - 2 * 86_400_000), quote_date: utcDay(now - 3 * 86_400_000),
    quote_price: '100', horizon_end: utcDay(now + 30 * 86_400_000),
    author: 'author', conclusion: 'undetermined', rationale: 'No supported central value.',
    countercase: 'New evidence may change the view.', revisit_when: 'Next verified release.',
    evidence: [{ label: 'Synthetic quote test only' }],
  }
  const run = (action, ...args) => spawnSync(
    engine, ['opportunity', action, '--assessment', assessment, ...args], { encoding: 'utf8' },
  )
  const digest = source => {
    writeFileSync(assessment, JSON.stringify(source))
    const result = run('digest')
    assert.equal(result.status, 0, result.error?.message ?? result.stderr)
    const hash = result.stdout.trim()
    assert.match(hash, /^[a-f0-9]{64}$/)
    return hash
  }
  const save = (hash, reviewedAt, dbPath = db) => {
    writeFileSync(review, JSON.stringify({
      assessment_sha256: hash, reviewer: 'independent', reviewed_at: reviewedAt,
    }))
    return run('save', '--review', review, '--db', dbPath)
  }

  const original = digest(draft)
  const past = stamp(now - 60_000)
  const pastOffset = zoned(now - 60_000, 9, '+09:00')
  for (const reviewedAt of [past, pastOffset]) {
    const saved = save(original, reviewedAt)
    assert.equal(saved.status, 0, saved.error?.message ?? saved.stderr)
    assert.equal(saved.stdout.trim(), original)
  }
  const previous = readFileSync(db)
  const revised = digest({ ...draft, quote_price: '101' })
  const futureOffset = zoned(now + 3_600_000, -5, '-05:00')
  for (const [reviewedAt, expected] of [
    [futureOffset, /reviewed_at is in the future/],
    [past.slice(0, -1), /reviewed_at/],
  ]) {
    for (const target of [db, absent]) {
      const rejected = save(revised, reviewedAt, target)
      assert.equal(rejected.status, 1, rejected.error?.message ?? rejected.stderr)
      assert.equal(rejected.stdout, '')
      assert.match(rejected.stderr, expected)
    }
    assert.deepEqual(readFileSync(db), previous)
    assert.equal(existsSync(absent), false)
  }
})

const jobs = process.platform === 'win32'
  ? join('.venv', 'Scripts', 'baibai-jobs.exe') : join('.venv', 'bin', 'baibai-jobs')

test('opportunity publication diagnoses an invalid source digest without R2 configuration', () => {
  const env = process.platform === 'win32' ? { SystemRoot: process.env.SystemRoot } : {}
  for (const digest of ['private-text-not-a-digest', 'a'.repeat(63), 'A'.repeat(64), 'a'.repeat(64) + '\n']) {
    const result = spawnSync(jobs, ['publish-opportunities', '--market', 'JP', '--source-sha256', digest],
      { encoding: 'utf8', env })
    assert.equal(result.status, 1, result.error?.message ?? result.stderr)
    assert.equal(result.stdout, '')
    assert.equal(result.stderr.trim(), 'opportunity publication failed: --source-sha256 requires 64 lowercase hexadecimal characters')
  }
})
