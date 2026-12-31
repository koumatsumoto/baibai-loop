import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import test from 'node:test'
import { gzipSync } from 'node:zlib'

const engine = process.platform === 'win32'
  ? join('.venv', 'Scripts', 'baibai-engine.exe') : join('.venv', 'bin', 'baibai-engine')

test('opportunity save rejects invalid inputs before opening its database', t => {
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
  const reviewable = run('digest', '--for-review')
  assert.equal(reviewable.status, 0, reviewable.error?.message ?? reviewable.stderr)
  assert.equal(reviewable.stdout.trim(), original)
  const past = stamp(now - 60_000)
  const pastOffset = zoned(now - 60_000, 9, '+09:00')
  for (const reviewedAt of [past, pastOffset]) {
    const saved = save(original, reviewedAt)
    assert.equal(saved.status, 0, saved.error?.message ?? saved.stderr)
    assert.equal(saved.stdout.trim(), original)
  }
  const previous = readFileSync(db)
  for (const path of [':memory:', './:memory:']) {
    const rejected = save(original, past, path)
    assert.equal(rejected.status, 1, rejected.error?.message ?? rejected.stderr)
    assert.equal(rejected.stdout, '')
    assert.match(rejected.stderr, /an opportunity store requires a file path; :memory: is not persistent/)
  }
  assert.equal(existsSync(':memory:'), false)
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

  writeFileSync(review, JSON.stringify({
    assessment_sha256: revised, reviewer: 'independent', reviewed_at: past,
  }))
  for (const [flag, path] of [['--assessment', assessment], ['--review', review]]) {
    const complete = readFileSync(path)
    writeFileSync(path, '{"broken": }\n')
    const rejected = run('save', '--review', review, '--db', absent)
    assert.equal(rejected.status, 1)
    assert.equal(rejected.stdout, '')
    assert.equal(rejected.stderr.trim(), `error: ${flag}: Expecting value: line 1 column 12 (char 11)`)
    assert.equal(existsSync(absent), false)
    writeFileSync(path, complete)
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

test('local opportunity preview identifies a failed --store without exposing its path', t => {
  const dir = mkdtempSync(join(tmpdir(), 'opportunity-preview-store-'))
  t.after(() => rmSync(dir, { recursive: true, force: true }))
  const missing = join(dir, 'not-yet-saved.sqlite')
  const foreign = join(dir, 'unrelated.sqlite')
  const sqlite = new DatabaseSync(foreign)
  sqlite.exec('CREATE TABLE unrelated (id INTEGER PRIMARY KEY)')
  sqlite.close()
  const original = readFileSync(foreign)
  for (const [path, type] of [[missing, 'FileNotFoundError'], [foreign, 'OperationalError']]) {
    const result = spawnSync(jobs, ['publish-opportunities', '--store', path, '--market', 'JP'],
      { encoding: 'utf8' })
    assert.equal(result.status, 1, result.error?.message ?? result.stderr)
    assert.equal(result.stdout, '')
    assert.equal(result.stderr.trim(),
      'opportunity publication failed: could not read the local preview database specified by --store (' + type + ')')
  }
  assert.equal(existsSync(missing), false)
  assert.deepEqual(readFileSync(foreign), original)
})

test('the reviewed comparison removes the same rights without changing trade returns', t => {
  const dir = mkdtempSync(join(tmpdir(), 'opportunity-comparison-'))
  t.after(() => rmSync(dir, { recursive: true, force: true }))
  const assessment = join(dir, 'assessment.json')
  const review = join(dir, 'review.json')
  const oldDb = join(dir, 'original.sqlite')
  const newDb = join(dir, 'reviewed.sqlite')
  const evidenceLabel = 'Synthetic distribution and rights'
  const legacy = {
    market: 'JP', ticker: '1234', share_class: 'ordinary', currency: 'JPY',
    as_of: '2026-12-09', quote_date: '2026-12-09', quote_price: '1030', horizon_end: '2027-12-09',
    author: 'author', conclusion: 'supported', rationale: 'Synthetic basis test only.',
    countercase: 'New evidence may change the view.', revisit_when: 'Next verified release.',
    evidence: [{ label: evidenceLabel }], current_value_per_share: '1100',
    scenarios: [{ label: 'Conditional', terminal_value: '1100', distributions: '30', probability: '1' }],
    probability_kind: 'subjective', probability_basis: 'One illustrative condition.',
  }
  const run = (action, ...args) => spawnSync(
    engine, ['opportunity', action, '--assessment', assessment, ...args], { encoding: 'utf8' },
  )
  const ok = result => {
    assert.equal(result.status, 0, result.error?.message ?? result.stderr)
    return result.stdout
  }
  const save = (hash, db) => {
    const signed = { assessment_sha256: hash, reviewer: 'independent', reviewed_at: '2026-12-09T10:00:00Z' }
    writeFileSync(review, JSON.stringify(signed))
    return run('save', '--review', review, '--db', db)
  }
  const preview = db => {
    const edition = JSON.parse(ok(spawnSync(jobs, ['publish-opportunities', '--store', db, '--market', 'JP'],
      { encoding: 'utf8' })))
    assert.equal(edition.status, 'ready')
    assert.equal(edition.items.length, 1)
    return edition.items[0]
  }

  writeFileSync(assessment, JSON.stringify(legacy))
  // This signed digest is from the native writer before the comparison field existed.
  const oldHash = ok(run('digest')).trim()
  assert.equal(oldHash, 'cc64c2ba2a5543bcb66101376a279c0764a62ccb426a0e0de12be494a4916a0f')
  const legacyMissingContext = run('digest', '--for-review')
  assert.equal(legacyMissingContext.status, 1)
  assert.equal(legacyMissingContext.stdout, '')
  assert.match(legacyMissingContext.stderr, /a valued assessment requires report_context/)
  const oldDraft = JSON.parse(ok(run('draft')))
  assert.equal(Object.hasOwn(oldDraft, 'ex_distribution_comparison'), false)
  const missing = save(oldHash, newDb)
  assert.equal(missing.status, 1)
  assert.match(missing.stderr, /a valued assessment requires report_context/)
  assert.equal(existsSync(newDb), false)
  // Open a retained fixture rather than submitting old bytes through the new authoring gate.
  const sqlite = new DatabaseSync(oldDb)
  sqlite.exec('CREATE TABLE current_opportunities (market TEXT, ticker TEXT, share_class TEXT, reviewed TEXT)')
  sqlite.prepare('INSERT INTO current_opportunities VALUES (?, ?, ?, ?)').run('JP', '1234', 'ordinary',
    JSON.stringify({ assessment: oldDraft, review: JSON.parse(readFileSync(review, 'utf8')) }))
  sqlite.close()
  const oldBytes = readFileSync(oldDb)
  const oldView = preview(oldDb)
  assert.equal(oldView.assessment_id, oldHash)
  assert.equal(Object.hasOwn(oldView, 'report_context'), false)
  assert.equal(oldView.comparison_quote_price, null)
  assert.equal(oldView.value_discount, null)
  assert.equal(oldView.value_upside, null)
  assert.deepEqual(readFileSync(oldDb), oldBytes)

  const comparison = (amount, label = evidenceLabel) => ({
    excluded_eligible_distribution_pv_per_share: amount, evidence_label: label,
  })
  for (const [amount, label, reason] of [
    ['30', 'No such cited label', /must identify one existing evidence label/],
    ['1030', evidenceLabel, /comparison_quote_price must be positive/],
    ['1031', evidenceLabel, /comparison_quote_price must be positive/],
  ]) {
    writeFileSync(assessment, JSON.stringify({ ...legacy, ex_distribution_comparison: comparison(amount, label) }))
    const rejected = run('digest')
    assert.equal(rejected.status, 1)
    assert.equal(rejected.stdout, '')
    assert.match(rejected.stderr, reason)
  }
  writeFileSync(assessment, JSON.stringify({ ...legacy, ex_distribution_comparison: comparison('30') }))
  const missingContextDigest = run('digest', '--for-review')
  assert.equal(missingContextDigest.status, 1)
  assert.equal(missingContextDigest.stdout, '')
  assert.match(missingContextDigest.stderr, /a valued assessment requires report_context/)
  const missingContext = save(ok(run('digest')).trim(), newDb)
  assert.equal(missingContext.status, 1)
  assert.match(missingContext.stderr, /a valued assessment requires report_context/)
  assert.equal(existsSync(newDb), false)

  const reportContext = {
    company_overview: 'Makes inspection equipment for manufacturers.',
    finance_and_growth: 'Maintenance sales lifted operating profit.',
  }
  // A J-Quants issue code is not a separate listed ticker, even with an otherwise valid review.
  writeFileSync(assessment, JSON.stringify({
    ...legacy, ticker: '12340', ex_distribution_comparison: comparison('30'),
  }))
  const rawCodeHash = ok(run('digest')).trim()
  assert.equal(JSON.parse(ok(run('draft'))).ticker, '12340')
  const rawCodeDb = join(dir, 'raw-code.sqlite')
  const rawCodeSave = save(rawCodeHash, rawCodeDb)
  assert.equal(rawCodeSave.status, 1)
  assert.equal(rawCodeSave.stdout, '')
  assert.match(rawCodeSave.stderr, /ticker must be a 4-character ASCII alphanumeric string/)
  assert.equal(existsSync(rawCodeDb), false)

  for (const [n, pv, price] of [['1234', '0', '1030'], ['156A', '30', '1000'], ['1235', null, null]]) {
    const db = join(dir, n + '.sqlite')
    writeFileSync(assessment, JSON.stringify({
      ...legacy, ticker: n,
      ...(pv == null ? {} : { ex_distribution_comparison: comparison(pv) }), report_context: reportContext,
    }))
    const hash = ok(run('digest', '--for-review')).trim()
    assert.equal(ok(run('digest')).trim(), hash)
    assert.notEqual(hash, oldHash)
    assert.equal(ok(save(hash, db)).trim(), hash)
    const item = preview(db)
    assert.equal(item.assessment_id, hash)
    assert.deepEqual(item.report_context, reportContext)
    assert.equal(item.quote_price, '1030')
    assert.equal(item.comparison_quote_price, price)
    assert.equal(item.current_value_per_share, '1100')
    assert.equal(item.value_discount, pv == null ? null : pv === '30'
      ? '0.09090909090909090909090909091' : '0.06363636363636363636363636364')
    assert.equal(item.value_upside, pv == null ? null : pv === '30' ? '0.1' : '0.06796116504854368932038834951')
    assert.deepEqual(item.scenarios, oldView.scenarios)
    assert.equal(item.scenarios[0].profit_per_share, '100')
    assert.equal(item.scenarios[0].return_fraction, '0.09708737864077669902912621359')
    for (const key of ['expected_profit_per_share', 'expected_return', 'probability_of_gain']) {
      assert.equal(item[key], oldView[key])
    }
    assert.equal(item.probability_of_gain, '1')
  }
})

test('US selection checks company evidence independently of shared research context', t => {
  const dir = mkdtempSync(join(tmpdir(), 'us-candidate-evidence-'))
  const db = join(dir, 'runs.sqlite')
  const app = join(dir, 'unused-app.sqlite')
  const day = '2025-11-28'
  const at = day + 'T20:00:00+00:00'
  const generation = 'fixture-stock-evidence'
  const method = 'us-multi-path-discovery-v1'
  const selection = 'selection-' + generation + '-' + method
  const subject = 'us:alpaca:00000000-0000-0000-0000-000000000001'
  const stock = { market: 'US', primary_mic: 'XNYS', ticker: 'EX.A' }
  const modelIds = ['company_financials', 'technical_analysis']
  const zip = data => gzipSync(JSON.stringify(data))
  const sqlite = new DatabaseSync(db)
  t.after(() => {
    sqlite.close()
    rmSync(dir, { recursive: true, force: true })
  })
  sqlite.exec(`
    PRAGMA user_version=8;
    CREATE TABLE model_generation (generation_id TEXT PRIMARY KEY, as_of TEXT, evaluation_time TEXT, header TEXT);
    CREATE TABLE generated_model (generation_id TEXT, model_id TEXT, subject TEXT, calculation_revision TEXT,
      payload_gzip BLOB, PRIMARY KEY(generation_id, model_id, subject)) WITHOUT ROWID;
    CREATE TABLE screening_selection (selection_id TEXT PRIMARY KEY, generation_id TEXT, published_at TEXT, payload_gzip BLOB);
  `)
  sqlite.prepare('INSERT INTO model_generation VALUES (?, ?, ?, ?)').run(generation, day, at, JSON.stringify({
    schema_version: 2, market: stock.market, generation_id: generation, as_of: day, evaluation_time: at,
    inputs: { fixture: { kind: 'sqlite_snapshot', reference: 'test', sha256: 'a'.repeat(64) } },
    subject_plan: {
      [subject]: { scope: 'stock', model_ids: modelIds },
      market: { scope: 'market', model_ids: ['market_context'] },
    },
  }))
  sqlite.prepare('INSERT INTO screening_selection VALUES (?, ?, ?, ?)').run(selection, generation, at, zip({
    generation_id: generation, universe_tickers: [subject],
    result: { policy: { method }, rows: [{
      instrument_id: subject, symbol: stock.ticker, primary_mic: stock.primary_mic,
      technical_state: 'matched', price_ready: true, missing_current: false,
      financial: {
        common_stock: true, operating_recovery: null,
        growth: { state: 'research_candidate', matched_paths: ['profit_growth'], missing: [] },
      },
    }] },
  }))
  const insert = sqlite.prepare('INSERT INTO generated_model VALUES (?, ?, ?, ?, ?)')
  const finance = zip({ ...stock, source: 'sec_edgar' })
  const technical = zip({ ...stock, price_source: 'alpaca_sip_daily_split' })
  insert.run(generation, modelIds[0], subject, 'test', finance)
  insert.run(generation, modelIds[1], subject, 'test', technical)
  insert.run(generation, 'market_context', 'market', 'test', zip({}))
  const run = (...args) => spawnSync(engine, [...args, '--market', stock.market, '--runs-path', db,
    '--generation-id', generation], { encoding: 'utf8' })
  const shortlist = () => run('investment-judgment', 'selection-context', '--scope', 'discover_new',
    '--request', 'Inspect the saved candidate', '--known-at', at, '--screening-selection-id', selection, '--db', app)
  const baseline = shortlist()
  assert.equal(baseline.status, 0, baseline.stderr + baseline.stdout)
  assert.equal(JSON.parse(baseline.stdout).candidates[0].instrument_id, subject)

  const update = sqlite.prepare('UPDATE generated_model SET payload_gzip=? WHERE model_id=?')
  const invalid = Buffer.from([0])
  update.run(invalid, 'market_context')
  const sameSelection = shortlist()
  assert.equal(sameSelection.status, 0, sameSelection.stderr + sameSelection.stdout)
  assert.equal(sameSelection.stdout, baseline.stdout)
  assert.equal(run('opportunity', 'evidence', '--subject', subject).status, 1)
  assert.equal(run('opportunity', 'evidence', '--subject', subject, '--model', modelIds[0]).status, 0)
  for (const [index, valid] of [finance, technical].entries()) {
    update.run(invalid, modelIds[index])
    const failed = shortlist()
    assert.equal(failed.status, 3)
    assert.equal(JSON.parse(failed.stdout).status, 'invalid_source')
    update.run(valid, modelIds[index])
  }
  const header = JSON.parse(sqlite.prepare('SELECT header FROM model_generation').get().header)
  header.subject_plan[subject].related_subjects = ['missing-sector']
  sqlite.prepare('UPDATE model_generation SET header=?').run(JSON.stringify(header))
  const mismatch = shortlist()
  assert.equal(mismatch.status, 3)
  assert.match(JSON.parse(mismatch.stdout).reason, /fixed model input is missing its shared subject context/)
  assert.equal(existsSync(app), false)
})
