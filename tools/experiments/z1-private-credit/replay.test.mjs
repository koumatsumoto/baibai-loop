import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createHash } from 'node:crypto';
import test from 'node:test';
import { readRelease } from './replay.mjs';
import { acquireRelease } from './acquire.mjs';

const sep = '2026-09-11';
const dec = '2026-12-10';
const series = { s: ['FL893067205', 'FL453067203', 'FL443067205'], t: ['FA893067205', 'FA453067203', 'FA443067205'] };
const units = {
  s: 'Billions of dollars; amounts outstanding end of period, not seasonally adjusted',
  t: 'Billions of dollars; quarterly figures are seasonally adjusted annual rates',
};
const rows = {
  [sep]: { s: [['1539.9'], ['470.2'], ['554.1']], t: [['105.7'], ['6.0'], ['50.0']] },
  [dec]: { s: [['1540.7', '1558.6'], ['474.8', '474.5'], ['549.1', '558.9']], t: [['91.1', '104.5'], ['24.2', '-1.2'], ['29.9', '64.0']] },
};

function doc(kind, releaseDate, edit = html => html) {
  const header = ['Line', 'Description', 'Series', '2025', '2026:Q2', ...(releaseDate === dec ? ['2026:Q3'] : [])];
  const cells = ([code, values]) => `<tr><th>0</th><th>stub</th><th><a>${code}</a></th><td>999.9</td>${values.map(v => `<td>${v}</td>`).join('')}</tr>`;
  const html = `${releaseDate === dec ? `<span class="tableunit">${units[kind]}</span>` : ''}<table id="f44${kind}">
    <thead><tr>${header.map(x => `<th>${x}</th>`).join('')}</tr></thead>
    <tbody>${series[kind].map((code, index) => cells([code, rows[releaseDate][kind][index]])).join('')}</tbody>
  </table><div class="lastUpdate" id="lastUpdate">Last Update: ${releaseDate === dec ? 'December 10' : 'September 11'}, 2026 </div>`;
  return { referenceUrl: `https://example.test/${kind}`, bytes: Buffer.from(edit(html)) };
}

test('keeps official-series acceptance values distinct across two synthetic release bodies', () => {
  const vintage = date => readRelease(date, doc('s', date), doc('t', date));
  const before = vintage(sep);
  const after = vintage(dec);
  const seriesValues = ({ tables }) => tables.map(table => table.series.map(row => row.observations.map(x => x.value)));
  assert.deepEqual(seriesValues(before), [[[1539.9], [470.2], [554.1]], [[105.7], [6], [50]]]);
  assert.deepEqual(seriesValues(after), [[[1540.7, 1558.6], [474.8, 474.5], [549.1, 558.9]], [[91.1, 104.5], [24.2, -1.2], [29.9, 64]]]);
  const [stock, flow] = after.tables;
  assert.equal(stock.basis, 'quarter_end_not_seasonally_adjusted');
  assert.equal(flow.basis, 'seasonally_adjusted_annual_rate');
  assert.equal(flow.referenceUrl, 'https://example.test/t');
  assert.equal(Object.hasOwn(flow, 'url'), false);
  assert.equal(Object.hasOwn(flow, 'fetchedAt'), false);
  assert.equal(stock.sha256, createHash('sha256').update(doc('s', dec).bytes).digest('hex'));
  assert.deepEqual(stock.series[0].observations.map(x => x.period), ['2026-Q2', '2026-Q3']);
});

test('does not combine mixed dates, stock/flow swaps or different quarter coverage', () => {
  assert.throws(() => readRelease(dec, doc('s', sep), doc('t', dec)), /embedded Fed release/);
  assert.throws(() => readRelease(dec, doc('t', dec), doc('s', dec)), /Missing official F4.4.s/);
  assert.throws(() => readRelease(dec, doc('s', dec), doc('t', dec, html => html.replace('2026:Q3', '2026:Q1'))), /different quarter coverage/);
});

test('offline CLI can replay another release without assigning provenance to local files', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'z1-replay-test-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const script = fileURLToPath(new URL('./replay.mjs', import.meta.url));
  const stockPath = join(dir, 'stock.html');
  const flowPath = join(dir, 'flow.html');
  const release = '2027-03-11';
  const edited = html => html.replace('December 10, 2026', 'March 11, 2027');
  const stock = doc('s', dec, edited).bytes;
  const flow = doc('t', dec, edited).bytes;
  await Promise.all([writeFile(stockPath, stock), writeFile(flowPath, flow)]);

  const run = date => spawnSync(process.execPath, [script, date, stockPath, flowPath], { encoding: 'utf-8' });
  const result = run(release);
  assert.equal(result.status, 0, result.stderr);
  const replayed = JSON.parse(result.stdout);
  assert.equal(replayed.releaseDate, release);
  assert.deepEqual(replayed.tables.map(table => table.sha256),
    [stock, flow].map(bytes => createHash('sha256').update(bytes).digest('hex')));
  assert.ok(replayed.tables.every(table => !Object.hasOwn(table, 'referenceUrl')));

  await writeFile(flowPath, doc('t', dec).bytes);
  const mixed = run(release);
  assert.equal(mixed.status, 1);
  assert.equal(mixed.stdout, '');
  assert.match(mixed.stderr, /embedded Fed release does not match/);
  const invalid = run('2027-02-30');
  assert.equal(invalid.status, 1);
  assert.match(invalid.stderr, /valid ISO release date/);
});

test('preserves zero and blank distinctly; rejects malformed data and units', () => {
  const readFlow = edit => readRelease(dec, doc('s', dec), doc('t', dec, edit)).tables[1].series[0];
  assert.deepEqual(readFlow(html => html.replace('91.1', '').replace('104.5', '0.0')).observations, [
    { period: '2026-Q2', value: null }, { period: '2026-Q3', value: 0 },
  ]);
  assert.throws(() => readFlow(html => html.replace('91.1', '91%')), /invalid value/);
  assert.throws(() => readFlow(html => html.replace('annual rates', 'annual levels')), /unexpected unit/);
  assert.throws(() => readFlow(html => html.replace('FA443067205', 'FA453067203')), /duplicate series/);
  assert.throws(() => readFlow(html => html.replace('2026:Q3', '2026:Q4')), /does not precede release/);
});

function acquisitionStub({ flowEdition = dec, status = 200, truncate = false } = {}) {
  return async (url, options) => {
    assert.equal(options.redirect, 'error');
    const kind = url.includes('_s.htm') ? 's' : 't';
    const release = kind === 's' ? dec : flowEdition;
    const edit = html => truncate
      ? html.replace('<th>2026:Q3</th>', '').replace(/<td>[^<]+<\/td><\/tr>/g, '</tr>')
      : html;
    return new Response(doc(kind, release, edit).bytes, {status, headers:{'content-type':'text/html; charset=utf-8'}});
  };
}

test('acquisition records exact bodies, independent receipts, and explicit latest quarter', async () => {
  let tick = 0;
  const { data, parts } = await acquireRelease(dec, 'current', {
    fetchBody: acquisitionStub(),
    clock: () => new Date(Date.UTC(2026, 11, 14, 6, 0, ++tick)),
  });
  assert.equal(data.latestQuarter, '2026-Q3');
  assert.deepEqual(data.originals.map(x => x.file), ['stock.html', 'flow.html']);
  assert.equal(new Set(data.originals.map(x => x.retrievedAt)).size, 2);
  for (const [i, receipt] of data.originals.entries()) {
    assert.match(receipt.url, /^https:\/\/www\.federalreserve\.gov\/releases\/z1\/current\/html\/f4_4_[st]\.htm$/);
    assert.equal(receipt.sizeBytes, parts[i].bytes.length);
    assert.equal(receipt.sha256, createHash('sha256').update(parts[i].bytes).digest('hex'));
  }
});

test('acquisition rejects same-scope truncation, mixed revisions, bad envelopes and wrong plan dates', async () => {
  const take = (stub, more = {}) => acquireRelease(dec, 'current', {
    fetchBody: acquisitionStub(stub), clock: () => new Date('2026-12-14T06:00:00Z'), ...more,
  });
  await assert.rejects(take({ truncate: true }), /coverage ends at 2026-Q2/);
  await assert.rejects(take({ flowEdition: sep }), /embedded Fed release/);
  await assert.rejects(take({ status: 206 }), /HTTP 206/);
  await assert.rejects(take({}, { expectedQuarter: '2026-Q2' }), /release plan quarter/);
  await assert.rejects(acquireRelease('2026-02-30', 'current'), /valid ISO release date/);
});

test('acquisition rejects a shared interior hole without treating an explicit null as absent', async () => {
  const take = insertPeriod => acquireRelease(dec, 'current', {
    fetchBody: async url => {
      const kind = url.includes('_s.htm') ? 's' : 't';
      const body = doc(kind, dec, html => html
        .replace('<th>2026:Q2</th>', `<th>${insertPeriod}</th><th>2026:Q2</th>`)
        .replace(/<td>999\.9<\/td>/g, '<td>999.9</td><td>ND</td>'));
      return new Response(body.bytes, { headers: { 'content-type': 'text/html' } });
    },
    clock: () => new Date('2026-12-14T06:00:00Z'),
  });
  await assert.rejects(take('2025:Q4'), /missing an interior quarter/);
  const { data } = await take('2026:Q1');
  assert.deepEqual(data.tables[0].series[0].observations[0], {period:'2026-Q1', value:null});
});
