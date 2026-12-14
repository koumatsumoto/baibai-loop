import { mkdir, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { readRelease } from './replay.mjs';

const official = 'https://www.federalreserve.gov/releases/z1/';
const initialQuarters = new Map([['2026-09-11', '2026-Q2'], ['2026-12-10', '2026-Q3']]);
const maxBody = 1024 * 1024;

export async function acquireRelease(date, mode, { fetchBody = fetch, clock = () => new Date(), expectedQuarter = initialQuarters.get(date) } = {}) {
  const parsed = new Date(date);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date) || !Number.isFinite(parsed.getTime()) ||
      parsed.toISOString().slice(0, 10) !== date || !['current', 'archive'].includes(mode)) {
    throw new Error('Expected a valid ISO release date and current or archive');
  }
  if (!/^\d{4}-Q[1-4]$/.test(expectedQuarter ?? '') ||
      (initialQuarters.has(date) && initialQuarters.get(date) !== expectedQuarter)) {
    throw new Error('Expected the release plan quarter as YYYY-Qn');
  }
  const prefix = mode === 'current' ? 'current/html/f4_4_' : `${date.replaceAll('-', '')}/html/F4_4_`;
  const parts = await Promise.all(['s', 't'].map(async (kind, i) => {
    const url = `${official}${prefix}${kind}.htm`;
    const response = await fetchBody(url, { redirect: 'error', signal: AbortSignal.timeout(30_000) });
    const type = response.headers.get('content-type') ?? '';
    if (response.status !== 200 || !/^text\/html(?:;|$)/i.test(type) || !response.body) {
      await response.body?.cancel();
      throw new Error(`F4.4.${kind}: expected full official HTML; HTTP ${response.status}`);
    }
    const chunks = [];
    let sizeBytes = 0;
    for await (const chunk of response.body) {
      sizeBytes += chunk.byteLength;
      if (sizeBytes > maxBody) throw new Error(`F4.4.${kind}: HTML exceeds the configured bound`);
      chunks.push(chunk);
    }
    const retrievedAt = clock().toISOString();
    if (retrievedAt.slice(0, 10) < date) throw new Error('Receipt UTC date precedes publication date');
    return { file: i === 0 ? 'stock.html' : 'flow.html', url, retrievedAt, sizeBytes, bytes: Buffer.concat(chunks, sizeBytes) };
  }));
  const data = readRelease(date, ...parts.map(({bytes, url}) => ({bytes, referenceUrl: url})));
  const quarters = data.tables[0].series[0].observations.map(({period}) => period).sort();
  const ordinal = period => Number(period.slice(0, 4)) * 4 + Number(period.at(-1));
  if (quarters.some((period, i) => i > 0 && ordinal(period) - ordinal(quarters[i - 1]) !== 1)) {
    throw new Error('Published coverage is missing an interior quarter');
  }
  const latestQuarter = quarters.at(-1);
  if (latestQuarter !== expectedQuarter) throw new Error(`Published coverage ends at ${latestQuarter}, expected ${expectedQuarter}`);
  const originals = parts.map(({bytes, ...entry}, i) => ({...entry, sha256: data.tables[i].sha256}));
  return { data: { ...data, latestQuarter, originals }, parts };
}

export async function stageRelease(date, output, mode, dependencies) {
  if (!output) throw new Error('Expected an output directory');
  const { data, parts } = await acquireRelease(date, mode, dependencies);
  await mkdir(output);
  for (const { file, bytes } of parts) await writeFile(join(output, file), bytes, { flag: 'wx' });
  // This descriptor is the readiness marker; callers must require it and successful exit.
  await writeFile(join(output, 'release.json'), JSON.stringify(data, null, 2) + '\n', { flag: 'wx' });
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const [date, output, mode = 'current', expectedQuarter, ...extra] = process.argv.slice(2);
    if (!date || !output || extra.length) throw new Error('Usage: node acquire.mjs RELEASE_DATE OUTPUT_DIRECTORY [current|archive] [EXPECTED_QUARTER]');
    await stageRelease(date, output, mode, { expectedQuarter });
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
