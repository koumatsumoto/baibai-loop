import { readdirSync, readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

const uiRoot = resolve(import.meta.dirname, '..')

function source(path: string): string {
  return readFileSync(resolve(uiRoot, path), 'utf8')
}

interface Rgb {
  readonly red: number
  readonly green: number
  readonly blue: number
}

const styles = source('src/styles.css')
const rootBlock = styles.match(/:root\s*\{(?<body>[\s\S]*?)\n\}/)?.groups?.body ?? ''

function declarations(css: string): ReadonlyMap<string, string> {
  const entries = new Map<string, string>()
  for (const [, name, value] of css.matchAll(/(--[\w-]+):\s*([^;]+);/g)) {
    entries.set(name, value.trim())
  }
  return entries
}

const tokens = declarations(rootBlock)
const themeMappings = declarations(styles.match(/@theme inline\s*\{(?<body>[\s\S]*?)\n\}/)?.groups?.body ?? '')

// Resolve aliases before measuring contrast.
function tokenValue(name: string, seen: readonly string[] = []): string {
  const value = tokens.get(name)
  if (value === undefined) throw new Error(`token ${name} is not declared in :root`)
  if (seen.includes(name)) throw new Error(`token ${name} resolves in a cycle`)
  const reference = value.match(/^var\((--[\w-]+)\)$/)
  if (reference === null) return value
  return tokenValue(reference[1], [...seen, name])
}

function srgbToLinear(channel: number): number {
  const ratio = channel / 255
  return ratio <= 0.04045 ? ratio / 12.92 : ((ratio + 0.055) / 1.055) ** 2.4
}

function linearToSrgb(channel: number): number {
  const clamped = Math.min(1, Math.max(0, channel))
  const encoded = clamped <= 0.0031308 ? 12.92 * clamped : 1.055 * clamped ** (1 / 2.4) - 0.055
  return Math.round(encoded * 255)
}

// Convert OKLCH to unclamped linear sRGB so out-of-gamut colors remain detectable.
function oklchToLinear(lightness: number, chroma: number, hue: number): readonly number[] {
  const radians = (hue * Math.PI) / 180
  const a = chroma * Math.cos(radians)
  const b = chroma * Math.sin(radians)
  const long = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3
  const medium = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3
  const short = (lightness - 0.0894841775 * a - 1.291485548 * b) ** 3
  return [
    4.0767416621 * long - 3.3077115913 * medium + 0.2309699292 * short,
    -1.2684380046 * long + 2.6097574011 * medium - 0.3413193965 * short,
    -0.0041960863 * long - 0.7034186147 * medium + 1.707614701 * short,
  ]
}

// Approximate sRGB conversion for the declared tokens; this is not a browser rendering test.
function oklchToRgb(lightness: number, chroma: number, hue: number): Rgb {
  const [red, green, blue] = oklchToLinear(lightness, chroma, hue)
  return { red: linearToSrgb(red), green: linearToSrgb(green), blue: linearToSrgb(blue) }
}

const OKLCH = /^oklch\(\s*([\d.]+)\s+([\d.]+)\s+([\d.]+)\s*\)$/i

function fitsInSrgb(value: string): boolean {
  const oklch = value.match(OKLCH)
  if (oklch === null) return true
  return oklchToLinear(Number(oklch[1]), Number(oklch[2]), Number(oklch[3])).every(
    (channel) => channel >= -0.0005 && channel <= 1.0005,
  )
}

function parseColor(value: string): Rgb {
  const hex = value.match(/^#([0-9a-f]{6})$/i)
  if (hex !== null) {
    const channels = Number.parseInt(hex[1], 16)
    return { red: (channels >> 16) & 0xff, green: (channels >> 8) & 0xff, blue: channels & 0xff }
  }
  const oklch = value.match(OKLCH)
  if (oklch === null) throw new Error(`cannot read a color from "${value}"`)
  return oklchToRgb(Number(oklch[1]), Number(oklch[2]), Number(oklch[3]))
}

function relativeLuminance({ red, green, blue }: Rgb): number {
  return 0.2126 * srgbToLinear(red) + 0.7152 * srgbToLinear(green) + 0.0722 * srgbToLinear(blue)
}

function contrastOf(foreground: Rgb, background: Rgb): number {
  const first = relativeLuminance(foreground)
  const second = relativeLuminance(background)
  const [lighter, darker] = first > second ? [first, second] : [second, first]
  return (lighter + 0.05) / (darker + 0.05)
}

function contrastRatio(foreground: string, background: string): number {
  return contrastOf(parseColor(foreground), parseColor(background))
}

// What a partly transparent text color actually becomes once it is drawn over its background.
function flatten(foreground: string, background: string, alpha: number): Rgb {
  const front = parseColor(foreground)
  const back = parseColor(background)
  const blend = (over: number, under: number): number => Math.round(over * alpha + under * (1 - alpha))
  return {
    red: blend(front.red, back.red),
    green: blend(front.green, back.green),
    blue: blend(front.blue, back.blue),
  }
}

it('keeps the startup shell empty unless JavaScript is disabled or the entry module fails', () => {
  const html = source('index.html')
  expect(html).toMatch(/<noscript>[^<]*JavaScript[^<]*<\/noscript>/)
  // A template is inert until the entry-module error handler uses it.
  const normal = html.replace(/<noscript>.*?<\/noscript>/s, '')
    .replace(/<template id="entry-module-failure">.*?<\/template>/s, '')
  expect(normal).toMatch(/<body>\s*<div id="root"><\/div>\s*<script type="module" src="\/src\/main\.tsx">/)
})

describe('brand assets', () => {
  it('wires the favicon, home-screen icon and shared logo asset', () => {
    expect(source('index.html')).toContain('<link rel="icon" href="/favicon.ico" sizes="16x16 32x32" />')
    expect(source('index.html')).toContain('<link rel="apple-touch-icon" href="/apple-touch-icon.png" />')
    expect(source('index.html')).toContain('<link rel="manifest" href="/manifest.webmanifest" />')
    expect(source('src/components/BrandMark.tsx')).toContain('src="/logo.png"')
  })

  it('provides opaque, correctly sized PWA and Apple Touch icons', () => {
    const manifest = JSON.parse(source('public/manifest.webmanifest')) as {
      display: string
      start_url: string
      icons: { src: string; sizes: string; type: string; purpose: string }[]
    }
    expect(manifest.display).toBe('standalone')
    expect(manifest.start_url).toBe('/')
    expect(manifest.icons).toEqual([
      { src: '/icon-192.png', sizes: '192x192', type: 'image/png', purpose: 'any' },
      { src: '/icon-512.png', sizes: '512x512', type: 'image/png', purpose: 'any' },
      { src: '/icon-maskable-512.png', sizes: '512x512', type: 'image/png', purpose: 'maskable' },
    ])
    for (const [file, size] of [
      ['apple-touch-icon.png', 180],
      ...manifest.icons.map(({ src, sizes }) => [src.slice(1), Number.parseInt(sizes, 10)] as const),
    ] as const) {
      const png = readFileSync(resolve(uiRoot, 'public', file))
      expect(png.subarray(0, 8).toString('hex'), file).toBe('89504e470d0a1a0a')
      expect(png.readUInt32BE(16), file).toBe(size)
      expect(png.readUInt32BE(20), file).toBe(size)
      // PNG color type 2 is RGB; no alpha channel or transparency chunk.
      expect(png[25], file).toBe(2)
      expect(png.includes(Buffer.from('tRNS')), file).toBe(false)
    }
  })

  it('matches browser chrome and the installed PWA splash to the canvas', () => {
    const manifest = JSON.parse(source('public/manifest.webmanifest')) as { background_color: string; theme_color: string }
    const canvas = tokenValue('--canvas')
    expect(manifest.background_color).toBe(canvas)
    expect(manifest.theme_color).toBe(canvas)
    expect(source('index.html')).toContain(`<meta name="theme-color" content="${canvas}" />`)
  })

  it('ships both 16px and 32px favicon frames', () => {
    const ico = readFileSync(resolve(uiRoot, 'public/favicon.ico'))
    expect(ico.readUInt16LE(2)).toBe(1)
    expect(ico.readUInt16LE(4)).toBe(2)
    expect([...ico.subarray(6, 8), ...ico.subarray(22, 24)]).toEqual([16, 16, 32, 32])
  })
})

describe('Japanese typography', () => {
  it('keeps Japanese text at its natural width and dates together', () => {
    expect(styles).not.toMatch(/\b(?:html|body)\s*\{[^}]*["']palt["']/)
    const time = styles.match(/\btime\s*\{([^}]*)\}/)?.[1] ?? ''
    expect(time).toMatch(/\btabular-nums\b/)
    expect(time).toMatch(/white-space:\s*nowrap|whitespace-nowrap/)
  })
})

describe('light-only appearance', () => {
  it('does not install theme persistence or dark palette overrides', () => {
    expect(source('index.html')).not.toContain('baibai-theme')
    expect(styles).not.toMatch(/\.dark\s*\{/)
  })
})

const VALUE_COLORS = ['--positive', '--destructive', '--profit', '--loss'] as const
const SERIES_COLORS = ['--chart-1', '--chart-2', '--chart-3'] as const

describe('brand palette', () => {
  // Use text and non-text contrast thresholds for their actual surfaces.
  it.each([
    // White portfolio cards and their selected/hovered rows both show these monetary values.
    ...VALUE_COLORS.flatMap((token) =>
      ['--surface', '--primary-soft'].map((background): [string, string, number] => [token, background, 4.5])),
    ['--primary-foreground', '--primary', 4.5],
    ['--primary-foreground', '--primary-hover', 4.5],
    ['--foreground', '--selection', 4.5],
    ['--primary-ink', '--surface', 4.5],
    ['--muted-foreground', '--surface-subtle', 4.5],
    ['--warning', '--surface', 4.5],
    ['--text-secondary', '--canvas', 4.5],
    ['--ring', '--canvas', 3],
    ['--ring', '--surface-subtle', 3],
    ['--ring', '--selection', 3],
    ['--ring', '--surface', 3],
    ['--input', '--surface', 3],
    ['--chart-edge', '--surface', 3],
    ...SERIES_COLORS.map((token): [string, string, number] => ['--chart-edge', token, 3]),
  ])('keeps %s legible on %s', (token, background, minimum) => {
    expect(contrastRatio(tokenValue(token), tokenValue(background))).toBeGreaterThanOrEqual(minimum)
  })

  // Tailwind only emits utilities for tokens exposed through @theme.
  it.each([...VALUE_COLORS, ...SERIES_COLORS, '--chart-edge'])('exposes %s as a utility', (token) => {
    expect(themeMappings.get(`--color${token.slice(1)}`)).toBe(`var(${token})`)
  })

  // CSS silently discards unresolved variable references.
  it('points no declaration at a token that no longer exists', () => {
    for (const [name, value] of [...themeMappings, ...tokens]) {
      const reference = value.match(/^var\((--[\w-]+)\)$/)
      if (reference === null) continue
      const declared = tokens.has(reference[1]) || themeMappings.has(reference[1])
      expect(declared, `${name} points at a missing token`).toBe(true)
    }
  })

  it('uses the artwork orange for primary actions, not for selection, returns or chart categories', () => {
    const mark = [...source('brand/logo.svg').matchAll(/fill="(#[0-9a-f]{6})"/gi)]
      .map((match) => match[1].toLowerCase())
    expect(mark).toEqual(['#f0872e', '#f3b845'])
    expect(tokenValue('--primary')).toBe(mark[0])
    const nonAction = [
      '--canvas', '--selection', '--surface-subtle', '--chart-edge',
      ...VALUE_COLORS, '--warning', ...SERIES_COLORS,
    ]
    for (const name of nonAction) expect(mark).not.toContain(tokenValue(name))
    const profit = tokenValue('--profit')
    for (const name of ['--selection', '--warning-surface', '--chart-edge', ...SERIES_COLORS]) {
      expect(profit).not.toBe(tokenValue(name))
    }
    const allocation = SERIES_COLORS.map((name) => tokenValue(name))
    expect(new Set(allocation).size).toBe(allocation.length)
    const components = componentSources((entry) => !entry.endsWith('.css')).join('\n').toLowerCase()
    for (const color of mark) expect(components).not.toContain(color)
  })

  it('orders the allocation tones from amber shares to honey reserves to light cream cash', () => {
    const [shares, reserves, cash] = ['--chart-1', '--chart-3', '--chart-2']
      .map((name) => relativeLuminance(parseColor(tokenValue(name))))
    expect(shares).toBeLessThan(reserves)
    expect(reserves).toBeLessThan(cash)
  })

  // Check palette classes, not Tailwind's built-in scale.
  it('paints with no color the theme layer does not export', () => {
    // Read roots from tokens so deleting a theme mapping cannot hide a missing class.
    const roots = new Set([...tokens.keys()].map((name) => name.slice(2).split('-')[0]))
    const missing = new Set<string>()
    for (const text of componentSources()) {
      for (const [, name] of text.matchAll(
        /\b(?:bg|text|border|ring|fill|stroke|from|via|to|outline|divide|caret|accent|decoration|placeholder)-([a-z][\w-]*)/g,
      )) {
        if (roots.has(name.split('-')[0]) && !themeMappings.has(`--color-${name}`)) missing.add(name)
      }
    }
    expect([...missing]).toEqual([])
  })

  it('keeps status colors independent from brand and accent tokens', () => {
    for (const token of [...VALUE_COLORS, '--warning']) {
      const declaration = tokens.get(token)
      expect(declaration).toBeDefined()
      expect(declaration).not.toMatch(/var\(--(?:brand|accent|primary|selection|chart)/)
    }
  })
})

// The warning banner uses an opaque surface and ink with a fixed contrast ratio.
const STATUS_FAMILIES = ['--warning'] as const
const STATUS_NAMES = 'positive|warning|destructive'

// Everything under src/ that can name a color, with the palette itself excludable: a token
// has to be declared somewhere, so a check about where a color is *used* has to skip it.
function componentSources(include: (entry: string) => boolean = () => true): readonly string[] {
  const root = resolve(uiRoot, 'src')
  return readdirSync(root, { encoding: 'utf8', recursive: true })
    .filter((entry) => /\.(?:tsx?|css)$/.test(entry) && include(entry))
    .map((entry) => readFileSync(resolve(root, entry), 'utf8'))
}

describe('status surfaces', () => {
  it.each(STATUS_FAMILIES)('keeps the ink on %s-surface at AA', (family) => {
    const ratio = contrastRatio(tokenValue(`${family}-ink`), tokenValue(`${family}-surface`))
    expect(ratio).toBeGreaterThanOrEqual(4.5)
  })

  // Keep the tested status colors inside sRGB so this approximation does not
  // rely on a browser-specific gamut mapping. It does not verify rendered pixels.
  it.each(STATUS_FAMILIES)('states %s-surface and its ink inside sRGB', (family) => {
    expect(fitsInSrgb(tokenValue(`${family}-surface`))).toBe(true)
    expect(fitsInSrgb(tokenValue(`${family}-ink`))).toBe(true)
  })

  it.each(STATUS_FAMILIES)('exposes %s-surface and its ink as utilities', (family) => {
    expect(themeMappings.get(`--color${family.slice(1)}-surface`)).toBe(`var(${family}-surface)`)
    expect(themeMappings.get(`--color${family.slice(1)}-ink`)).toBe(`var(${family}-ink)`)
  })

  // The supported spellings checked here for a translucent status fill: the plain alpha,
  // the arbitrary alpha, the variable shorthand, and an arbitrary value that names the token.
  // The opaque hover mixes are deliberately not matched — they name `-surface` and `-ink`.
  it('paints no status color as a translucent fill', () => {
    const patterns = [
      new RegExp(`\\bbg-(?:${STATUS_NAMES}|profit|loss)(?:-surface|-ink)?/(?:\\d+|\\[[^\\]]*\\])`, 'g'),
      new RegExp(`\\bbg-\\(--(?:${STATUS_NAMES}|profit|loss)\\)`, 'g'),
      new RegExp(`\\bbg-\\[[^\\]]*var\\(--(?:${STATUS_NAMES}|profit|loss)\\)[^\\]]*\\]`, 'g'),
    ]
    const found = componentSources().flatMap((text) =>
      patterns.flatMap((pattern) => [...text.matchAll(pattern)].map(([used]) => used)),
    )
    expect(found).toEqual([])
  })

  // The family color is a mark color, not a text color for its own surface: --warning on
  // --warning-surface is 4.4 and --destructive on its own 4.1. This catches the pair written
  // into one class string; a fill on a parent and the text on a child are not visible to a
  // regex, which is why the palette states the rule as well.
  it('writes on a status surface with that family ink', () => {
    const pattern = new RegExp(
      `\\bbg-(${STATUS_NAMES})-surface\\b[^"'\`]*\\btext-\\1\\b(?!-)|\\btext-(${STATUS_NAMES})\\b(?!-)[^"'\`]*\\bbg-\\2-surface\\b`,
      'g',
    )
    const found = componentSources().flatMap((text) =>
      [...text.matchAll(pattern)].map(([used]) => used),
    )
    expect(found).toEqual([])
  })

  // A dimmed status text keeps its own family's surface underneath, so the alpha it is written
  // at is measurable — and has to clear AA at that alpha, not at full strength.
  it('keeps a dimmed status ink legible on its own surface', () => {
    const dimmed = new RegExp(`\\btext-(${STATUS_NAMES})-ink/(\\d+)`, 'g')
    const uses = componentSources().flatMap((text) => [...text.matchAll(dimmed)])
    for (const [, family, alpha] of uses) {
      const drawn = flatten(
        tokenValue(`--${family}-ink`),
        tokenValue(`--${family}-surface`),
        Number(alpha) / 100,
      )
      expect(
        contrastOf(drawn, parseColor(tokenValue(`--${family}-surface`))),
        `text-${family}-ink/${alpha}`,
      ).toBeGreaterThanOrEqual(4.5)
    }
  })
})
