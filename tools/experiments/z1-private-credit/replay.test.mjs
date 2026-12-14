import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import test from 'node:test';
import { readRelease } from './replay.mjs';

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
