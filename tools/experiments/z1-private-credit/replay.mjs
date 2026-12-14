import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { pathToFileURL } from 'node:url';

const tables = {
  s: {
    unitLabel: 'Billions of dollars; amounts outstanding end of period, not seasonally adjusted',
    basis: 'quarter_end_not_seasonally_adjusted',
    series: ['FL893067205', 'FL453067203', 'FL443067205'],
  },
  t: {
    unitLabel: 'Billions of dollars; quarterly figures are seasonally adjusted annual rates',
    basis: 'seasonally_adjusted_annual_rate',
    series: ['FA893067205', 'FA453067203', 'FA443067205'],
  },
};
const monthNames = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'];

function plain(html) {
  return html.replace(/<[^>]*>/g, '').replace(/&nbsp;|&#160;/gi, ' ').trim();
}

function embeddedRelease(html) {
  const published = html.match(/<div\b[^>]*\bid=["']lastUpdate["'][^>]*>\s*Last Update:\s*(\w+)\s+(\d{1,2}),\s+(\d{4})\s*<\/div>/i);
  if (!published) throw new Error('Missing embedded Fed release date');
  const [, month, day, year] = published;
  const monthIndex = monthNames.indexOf(month) + 1;
  if (!monthIndex) throw new Error('Unrecognized Fed release month');
  return `${year}-${String(monthIndex).padStart(2, '0')}-${day.padStart(2, '0')}`;
}

function readTable({ bytes, referenceUrl }, releaseDate, kind) {
  const html = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  const spec = tables[kind];
  if (embeddedRelease(html) !== releaseDate) throw new Error(`F4.4.${kind}: embedded Fed release does not match ${releaseDate}`);
  const table = html.match(new RegExp(`<table\\b[^>]*\\bid=["']f44${kind}["'][^>]*>([\\s\\S]*?)<\\/table>`, 'i'));
  if (!table) throw new Error(`Missing official F4.4.${kind} table`);
  const unit = html.match(/<span\b[^>]*\bclass=["']tableunit["'][^>]*>([\s\S]*?)<\/span>/i);
  // The first F4.4 publication omits the caption; the two canonical table IDs still distinguish levels from SAAR flows.
  if (unit ? plain(unit[1]) !== spec.unitLabel : releaseDate !== '2026-09-11') {
    throw new Error(`F4.4.${kind}: unexpected unit caption`);
  }
  const matrix = Array.from(table[1].matchAll(/<tr\b[^>]*>([\s\S]*?)<\/tr>/gi), ([, row]) =>
    Array.from(row.matchAll(/<t([hd])\b[^>]*>([\s\S]*?)<\/t\1>/gi), match => plain(match[2])));
  const [header, ...rows] = matrix;
  if (header?.slice(0, 3).join('|') !== 'Line|Description|Series') throw new Error(`F4.4.${kind}: unexpected column headings`);

  const quarters = header.slice(3).flatMap((label, i) => {
    if (/^\d{4}$/.test(label)) return [];
    if (!/^\d{4}:Q[1-4]$/.test(label)) throw new Error(`F4.4.${kind}: unexpected period ${label}`);
    const period = label.replace(':', '-');
    const quarterEnd = ['03-31', '06-30', '09-30', '12-31'][Number(period.at(-1)) - 1];
    if (`${period.slice(0, 4)}-${quarterEnd}` >= releaseDate) throw new Error(`F4.4.${kind}: period ${period} does not precede release`);
    return [{ period, index: i + 3 }];
  });
  if (!quarters.length || new Set(quarters.map(q => q.period)).size !== quarters.length) throw new Error(`F4.4.${kind}: missing or duplicate quarters`);

  const values = spec.series.map(code => {
    const matching = rows.filter(row => row[2] === code);
    if (matching.length !== 1 || matching[0].length !== header.length) throw new Error(`F4.4.${kind}: incomplete/duplicate series ${code}`);
    return {
      code,
      label: matching[0][1],
      observations: quarters.map(({ period, index }) => {
        const raw = matching[0][index];
        if (/^(?:|ND|--|—|&mdash;|&#8212;)$/i.test(raw)) return { period, value: null };
        if (!/^[+-]?\d+(?:\.\d+)?$/.test(raw) || !Number.isFinite(Number(raw))) throw new Error(`F4.4.${kind}: invalid value for ${code} ${period}`);
        return { period, value: Number(raw) };
      }),
    };
  });
  return {
    table: `F4.4.${kind}`,
    referenceUrl,
    sha256: createHash('sha256').update(bytes).digest('hex'),
    unit: 'USD_billion',
    basis: spec.basis,
    series: values,
  };
}

export function readRelease(releaseDate, stock, flow) {
  const tables = [readTable(stock, releaseDate, 's'), readTable(flow, releaseDate, 't')];
  const scope = ({ series }) => series[0].observations.map(({ period }) => period).sort().join(',');
  if (scope(tables[0]) !== scope(tables[1])) throw new Error('Released stock and flow have different quarter coverage');
  return { releaseDate, tables };
}

function sources(releaseDate) {
  const dir = {
    '2026-09-11': '20260911/html/F4_4_',
    '2026-12-10': 'current/html/f4_4_',
  }[releaseDate];
  if (!dir) throw new Error('This pilot supports only the 2026-09-11 and 2026-12-10 publications');
  return ['s', 't'].map(kind => `https://www.federalreserve.gov/releases/z1/${dir}${kind}.htm`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const [releaseDate, stockPath, flowPath, ...extra] = process.argv.slice(2);
    if (!releaseDate || !stockPath || !flowPath || extra.length) throw new Error('Usage: node replay.mjs RELEASE_DATE STOCK_HTML FLOW_HTML');
    const [stockUrl, flowUrl] = sources(releaseDate);
    const [stock, flow] = await Promise.all([readFile(stockPath), readFile(flowPath)]);
    console.log(JSON.stringify(readRelease(releaseDate, { bytes: stock, referenceUrl: stockUrl }, { bytes: flow, referenceUrl: flowUrl }), null, 2));
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
