import { createElement } from 'react'
import { renderToStaticMarkup as renderRawMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { describe, expect, it, vi } from 'vitest'

import { ApiError } from '../src/api/client'
import { opportunityReadFailure, parseOpportunityView, publicOpportunityEvidence } from '../src/api/opportunities'
import type { OpportunityItem } from '../src/api/types'
import * as infoHint from '../src/components/InfoHint'
import { OpportunityDetail } from '../src/components/OpportunityDetail'
import { SectorIcon } from '../src/components/SectorIcon'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { OpportunityList } from '../src/pages/OpportunityPage'
import { renderReportMarkup as renderToStaticMarkup } from './report-markup'

const item = {
  assessment_id: 'assessment-synthetic', market: 'US', ticker: 'XXXX', share_class: 'common',
  currency: 'USD', as_of: '2026-12-09', quote_date: '2026-12-08', quote_price: '100.00',
  horizon_end: '2027-12-09', conclusion: 'undetermined',
  rationale: '<b>原典の留保</b>', countercase: '需要が弱い場合', revisit_when: '次の定期開示',
  evidence: [
    { label: '発行体の一次資料', public_url: 'https://www.sec.gov/Archives/edgar/data/1234/report.htm' },
    { label: '保存資料', public_url: 'https://bucket.r2.cloudflarestorage.com/private/path' },
  ],
  comparison_quote_price: '100', current_value_per_share: '125', value_discount: '0.2', value_upside: '0.25',
  scenarios: [{
    label: '基本', terminal_value: '110', distributions: '0', profit_per_share: '10', return_fraction: '0.1', price_return_fraction: '0.1',
  }],
} satisfies OpportunityItem

const frame = {
  schema_version: 1, status: 'ready', market: 'US', generation: 'd'.repeat(64),
  published_at: '2026-12-09T12:45:00+00:00', items: [item],
}

function renderListWithHint(items: OpportunityItem[]) {
  const info = vi.spyOn(infoHint, 'InfoHint')
  try {
    const html = renderToStaticMarkup(createElement(TooltipProvider, null, createElement(MemoryRouter, null,
      createElement(OpportunityList, { items, selected: null }))))
    const hint = info.mock.calls
      .filter(([props]) => props.label === 'レポート一覧')
      .map(([props]) => renderToStaticMarkup(props.children)).join('')
    return { html, hint }
  } finally {
    info.mockRestore()
  }
}

function renderDetailWithHint(entry: OpportunityItem, label: string, render = renderToStaticMarkup) {
  const info = vi.spyOn(infoHint, 'InfoHint')
  try {
    const html = render(createElement(TooltipProvider, null, createElement(OpportunityDetail, { item: entry })))
    const hint = info.mock.calls.filter(([props]) => props.label === label)
      .map(([props]) => render(props.children)).join('')
    return { html, hint }
  } finally {
    info.mockRestore()
  }
}

describe('published opportunities', () => {
  it('shows a reviewed comparison, not an order or allocation, and leaves unestimated results blank', () => {
    const saved = parseOpportunityView(frame, 'us')
    const html = renderToStaticMarkup(createElement(OpportunityDetail, { item: saved.items[0] }))
    expect(html).toContain('割安の判断は保留')
    expect(html).toContain('100.00 USD')
    expect(html).toContain('推定1株価値（配当抜き）</dt><dd>125 USD</dd>')
    expect(html).toContain('割安度（価値比）</dt><dd>20.0%</dd>')
    expect(html).toContain('推定価値との差（比較価格比）</dt><dd>25.0%</dd>')
    expect(html).toContain('10 USD（10.0%）')
    expect(html).not.toMatch(/未算出|期待損益|期待収益率|利益となる確率/)
    expect(html).toContain('&lt;b&gt;原典の留保&lt;/b&gt;')
    expect(html).toContain('href="https://www.sec.gov/Archives/edgar/data/1234/report.htm"')
    expect(html).toContain('rel="noreferrer noopener"')
    expect(html).toContain('保存資料')
    expect(html).not.toContain('tradingview.com')
    expect(html).not.toMatch(/bucket\.r2|買付株数|現金残高|投入金額|発注指値/)
  })


  it('keeps all approved external links visible and all other labels in one closed disclosure without rewriting them', () => {
    const renderSources = (evidence: OpportunityItem['evidence']) => {
      const detail = renderToStaticMarkup(createElement(OpportunityDetail, { item: { ...item, evidence } }))
      return detail.slice(detail.indexOf('id="sources"'), detail.indexOf('</section>', detail.indexOf('id="sources"')))
    }
    const first = { label: '公表資料A', public_url: 'https://www.sec.gov/Archives/edgar/data/1234/report.htm' }
    const second = { label: '公表資料B', public_url: 'https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100ABCD.pdf' }
    const longLabel = '固定資料 識別子 abcdef123456 （原典参照） <略さない>'
    const rejected = { label: '外部リンク未承認', public_url: 'https://example.com/report' }
    const mixed = renderSources([{ label: longLabel }, first, rejected, second, { label: longLabel }])
    const [visible, folded] = mixed.split('<details class="type-body">')
    expect(visible).toMatch(/href="https:\/\/www\.sec\.gov\/Archives\/edgar\/data\/1234\/report\.htm"[^>]*>公表資料A<\/a>[\s\S]*href="https:\/\/disclosure2dl\.edinet-fsa\.go\.jp\/searchdocument\/pdf\/S100ABCD\.pdf"[^>]*>公表資料B<\/a>/)
    expect(visible).not.toMatch(/固定資料|外部リンク未承認|<details/)
    expect(folded).toMatch(/<summary[^>]*>その他の参照資料<\/summary>[\s\S]*<li>固定資料 識別子 abcdef123456 （原典参照） &lt;略さない&gt;<\/li><li>外部リンク未承認<\/li><li>固定資料 識別子 abcdef123456 （原典参照） &lt;略さない&gt;<\/li>/)
    expect(folded).not.toMatch(/href=|https:\/\/example\.com/)
    expect(mixed).not.toMatch(/<details[^>]*\bopen(?:=|[ >])/)
    expect(renderSources([first])).not.toMatch(/<details|参照資料/)
    const plain = renderSources([rejected])
    expect(plain).toMatch(/<details class="type-body"><summary[^>]*>参照資料<\/summary>[\s\S]*<li>外部リンク未承認<\/li>/)
    expect(plain).not.toMatch(/href=|その他の参照資料/)
    expect(renderSources([])).toBe('')
  })

  it.each([
    ['JP', 'JPY', '1030.5000', '1,030.<span class="numeric-fraction">5000</span> JPY', '1 JPY未満の利益'],
    ['US', 'USD', '17.94000', '17.<span class="numeric-fraction">94000</span> USD', '0.<span class="numeric-fraction">01</span> USD未満の利益'],
  ] as const)('styles only formatted %s values while retaining digits, business copy and dates', (market, currency, quote, styledQuote, styledSmallProfit) => {
    const report: OpportunityItem = { ...item, market, currency, ticker: market === 'JP' ? '130A' : 'BRK.B',
      quote_price: quote, comparison_quote_price: '15.20', current_value_per_share: '19.2889',
      value_discount: '0.03891', value_upside: '0.10412', expected_profit_per_share: '0.001',
      expected_return: '0.00049', probability_of_gain: '0.999999', probability_kind: 'observed',
      rationale: '原本では約1.230億円、前年同期は8.50%。', evidence: [{ label: '資料1.09（第1.5版）' }],
      scenarios: [
        { label: '1.5%を想定', terminal_value: market === 'JP' ? '903.7485' : '15.73338', distributions: '0.00', profit_per_share: market === 'JP' ? '-126.7515' : '-2.20662', return_fraction: '-0.123', price_return_fraction: '-0.123', probability: '0.2' },
        { label: '回復', terminal_value: market === 'JP' ? '1122.72975' : '19.54563', distributions: '1.05', profit_per_share: market === 'JP' ? '93.27975' : '2.65563', return_fraction: market === 'JP' ? '0.09051892285395439' : '0.1480284280936455', price_return_fraction: '0.0895', probability: '0.8' },
      ],
    }
    const list = renderRawMarkup(createElement(TooltipProvider, null, createElement(MemoryRouter, null,
      createElement(OpportunityList, { items: [report], selected: null }))))
    const { html: detail, hint: scenarioHint } = renderDetailWithHint(report, '1株価格損益', renderRawMarkup)
    const fraction = (whole: string, digits: string, suffix: string) =>
      `${whole}.<span class="numeric-fraction">${digits}</span>${suffix}`

    for (const html of [list, detail]) {
      expect(html).toContain(styledQuote)
      expect(html).toContain(fraction('3', '9', '%'))
      expect(html).toContain(fraction('0', '0', '%超'))
      expect(html).toContain(fraction('99', '9', '%超'))
      expect(html).toContain(fraction('-12', '3', '%'))
      expect(html).toContain('評価日 <time dateTime="2026-12-09">2026-12-09</time>')
      expect(html).not.toContain('2026-12-08')
      expect(html).toContain(report.ticker + ' ·')
      expect(html).toContain('1.5%を想定')
    }
    expect(list).toContain('<span class="sr-only">条件別価格収益率（配当抜き・累計の最小・最大） 1.5%を想定：-12.3% ／ 回復：9.0%</span>')
    expect(list).not.toMatch(/期間末|2027-12-09/)
    expect(detail).toContain('期間末 <time dateTime="2027-12-09">2027-12-09</time>')
    expect(detail).toContain(styledSmallProfit)
    expect(detail).toContain(fraction('10', '4', '%'))
    expect(detail).toContain(market === 'JP' ? '約-127 JPY' : fraction('約-2', '21', ' USD'))
    expect(detail).toContain(fraction('20', '0', '%'))
    expect(detail).toContain(market === 'JP' ? fraction('903', '7485', ' JPY') : fraction('15', '73338', ' USD'))
    expect(detail).toContain(fraction('0', '00', ' ' + currency))
    expect(detail).toContain('原本では約1.230億円、前年同期は8.50%。')
    expect(detail).toContain('資料1.09（第1.5版）')
    expect(detail).not.toContain('目盛りは銘柄別')
    expect(scenarioHint).toContain('中央<span class="type-numeric">' + fraction('0', '0', '%') + '</span>です。')
  })

  it.each([undefined, null, 'NaN', 0.1])('rejects a missing or malformed price return projection (%s)', price_return_fraction => {
    const invalid = { ...item, scenarios: [{ ...item.scenarios[0], price_return_fraction }] }
    expect(() => parseOpportunityView({ ...frame, items: [invalid] }, 'us')).toThrow('Invalid opportunity view')
  })

  it('keeps model count to the left of the existing info button without adding one to an empty list', () => {
    const detail = renderToStaticMarkup(createElement(OpportunityDetail, {
      item: { ...item, model_assessments: [{ model_id: 'company_financials', strength: 0, confidence: 'low', summary: '試験' }] },
    }))
    expect(detail).toMatch(/<h3[^>]*>7モデルの評価<\/h3><span[^>]*>収録 1\/7<\/span><\/div><button[^>]*aria-label="モデルの強さと信頼度の説明"[^>]*class="[^"]*size-11[^"]*"/)
    expect(renderListWithHint([]).html).not.toContain('aria-label="レポート一覧の説明"')
  })

  it.each([
    ['jp', { market: 'JP', currency: 'JPY', ticker: '2436',
      quote_price: '451', comparison_quote_price: '443.22', current_value_per_share: '445.53',
      value_discount: '0.005184836037977240589859268736', value_upside: '0.005211858670637606606200081224',
      rationale: '予想配当8円の現在価値7.78円を比較に用いる。' }, '0.5%', '約443 JPY'],
    ['us', { market: 'US', currency: 'USD', ticker: 'EBF', primary_mic: 'XNYS',
      quote_price: '18.31', comparison_quote_price: '17.26', current_value_per_share: '19.55',
      value_discount: '0.1171355498721227621483375959', value_upside: '0.1326767091541135573580533024',
      rationale: '配当の額面合計1.05 USDを比較に用い、時間価値は織り込まない。' }, '11.7%', '17.26 USD'],
  ] as const)('explains the shared comparison without replacing the published dividend basis (%s)', (route, comparison, discount, price) => {
    const saved = parseOpportunityView({ ...frame, market: comparison.market, items: [{ ...item, ...comparison }] }, route)
    const { html, hint } = renderListWithHint(saved.items)
    const detail = renderToStaticMarkup(createElement(OpportunityDetail, { item: saved.items[0] }))

    expect(hint).toContain('見込配当（現行方式では現在価値）')
    expect(html).toContain(`>${discount}</span>`)
    expect(html).not.toContain('現行方式では現在価値')
    expect(detail).toContain(`配当控除後価格 ${price}`)
    expect(detail).toContain(comparison.rationale)
    expect(saved.items[0].comparison_quote_price).toBe(comparison.comparison_quote_price)
  })

  it.each([
    {
      ...item, market: 'JP', currency: 'JPY', ticker: '7239', share_class: 'ordinary',
      quote_price: '2318', comparison_quote_price: '2217.63', current_value_per_share: '2072.3',
      scenarios: [
        { label: '採算改善が定着', terminal_value: '2258.81', distributions: '109.4', profit_per_share: '50.21',
          return_fraction: '0.02166091458153580672993960311', price_return_fraction: '-0.0255349439171700' },
        { label: '減産・原価高', terminal_value: '2007.83', distributions: '109.4', profit_per_share: '-200.77',
          return_fraction: '-0.08661345987920621225194132873', price_return_fraction: '-0.1338093183779120' },
      ],
    },
    {
      ...item, market: 'US', currency: 'USD', ticker: 'TAP', share_class: 'B',
      quote_price: '37.76', comparison_quote_price: null, current_value_per_share: '35.58',
      scenarios: [
        { label: '販売減を補う', terminal_value: '35.58', distributions: '3.84', profit_per_share: '1.66',
          return_fraction: '0.04396186440677966101694915254', price_return_fraction: '-0.0577330508474576' },
        { label: '予想下限', terminal_value: '31.09', distributions: '3.84', profit_per_share: '-2.83',
          return_fraction: '-0.07494703389830508474576271186', price_return_fraction: '-0.1766419491525424' },
      ],
    },
  ] satisfies OpportunityItem[])('prices the list range without a distribution while preserving the signed total in detail ($ticker)', report => {
    // A positive displayed return can depend entirely on receiving a distribution.
    expect(Number(report.scenarios[0].terminal_value)).toBeLessThan(Number(report.quote_price))
    expect(Number(report.scenarios[0].return_fraction)).toBeGreaterThan(0)
    const { html, hint } = renderListWithHint([report])
    expect(hint).toContain('価格収益率：配当抜き、現地通貨、投資家の税・売買費用控除前。分配を含む試算は詳細で確認できます。')
    const [positive, negative] = report.scenarios
    expect(Number(positive.price_return_fraction)).toBeLessThan(0)
    expect(html).toContain(report.ticker === '7239'
      ? '減産・原価高：-13.4% ／ 採算改善が定着：-2.6%'
      : '予想下限：-17.7% ／ 販売減を補う：-5.8%')
    const detail = renderToStaticMarkup(createElement(OpportunityDetail, { item: report }))
    const [chart, afterChart] = detail.split('</figure>')
    expect(chart).toContain(report.ticker === '7239' ? '約-59 JPY（-2.6%）' : '-2.18 USD（-5.8%）')
    expect(chart).not.toContain('fill-profit')
    expect(chart.match(/fill-loss/g)).toHaveLength(2)
    expect(afterChart).toContain(report.ticker === '7239' ? '分配込みの損益 約50 JPY（2.2%）' : '分配込みの損益 1.66 USD（4.4%）')
    expect(Number(negative.price_return_fraction)).toBeLessThan(Number(negative.return_fraction))
  })

  it('notes a mixed distribution case even when the extrema receive no distribution', () => {
    const cases: OpportunityItem['scenarios'] = [
      { label: '弱気', terminal_value: '2515.43', distributions: '0.00', profit_per_share: '-102.57',
        return_fraction: '-0.03917876241405653170359052712', price_return_fraction: '-0.03917876241405653170359052712' },
      { label: '中心の配当条件', terminal_value: '2898.21', distributions: '52', profit_per_share: '332.21',
        return_fraction: '0.1268945760122230710466004584', price_return_fraction: '0.1070320855614973' },
      { label: '強気', terminal_value: '3171.62', distributions: '0', profit_per_share: '553.62',
        return_fraction: '0.2114667685255920550038197097', price_return_fraction: '0.2114667685255920550038197097' },
    ]
    const report: OpportunityItem = {
      ...item, ticker: '7481', market: 'JP', currency: 'JPY', share_class: 'ordinary', quote_price: '2618', scenarios: cases,
    }
    expect(renderListWithHint([report]).hint).toContain('分配を含む試算は詳細で確認できます。')
    const { hint } = renderListWithHint([{ ...report, scenarios: [cases[0], cases[2]] }])
    expect(hint).toContain('価格収益率：配当抜き、現地通貨、投資家の税・売買費用控除前。</p>')
    expect(hint).not.toContain('分配を含む試算は詳細で確認できます。')
  })

  describe.each([
    ['jp', 'JP', 'JPY'], ['us', 'US', 'USD'],
  ] as const)('%s conclusion contract', (route, market, currency) => {
    it.each([
      ['supported', '支持', '割安の根拠あり'],
      ['not_supported', '不支持', '割安の仮説を支持せず'],
      ['undetermined', '判断保留', '割安の判断は保留'],
    ])('shows the published conclusion separately from positive discount in the list and detail (%s)', (conclusion, shortLabel, label) => {
      const view = parseOpportunityView({ ...frame, market, items: [{ ...item, market, currency, conclusion }] }, route)
      const { html: list, hint: listHint } = renderListWithHint(view.items)
      const { html: detail, hint: detailHint } = renderDetailWithHint(view.items[0], '割安評価')
      expect(list).toContain(`<span aria-hidden="true">${shortLabel}</span><span class="sr-only">${label}</span>割安度`)
      expect(list).toContain('>20.0%</span>')
      expect(detail).toContain(label)
      const explanation = '割安度がプラスでも、前提や反証次第で支持とは限りません。'
      expect(listHint).toContain(explanation)
      expect(detailHint).toContain(explanation)
      expect(list).not.toContain(explanation)
      expect(detail).not.toContain(explanation)
    })

    it('distinguishes no residual shareholder value from an unknown value in the list', () => {
      const base = { ...item, market, currency, value_discount: null, scenarios: [] }
      const { items } = parseOpportunityView({ ...frame, market, items: [
        { ...base, assessment_id: 'zero', ticker: 'AAA', current_value_per_share: '0', value_upside: '-1' },
        { ...base, assessment_id: 'unknown', ticker: 'BBB', current_value_per_share: null, value_upside: null },
      ] }, route)
      const { html, hint } = renderListWithHint(items)
      const [zero, unknown] = html.split('<li>').slice(1)
      expect(zero.replace(/<[^>]*>/g, '')).toContain('推定1株価値0 ' + currency)
      expect(zero).not.toMatch(/未算出|割安度|\b0(?:\.0)?%/)
      expect(zero).toContain(`type-heading text-foreground">0 ${currency}</span>`)
      expect(unknown).toContain('type-meta font-normal text-muted-foreground">未算出</span>')
      expect(unknown).not.toMatch(/>—<|class="sr-only">未算出/)
      expect(unknown).not.toContain('推定1株価値')
      expect(hint).not.toContain('割安度＝')
      expect(hint).not.toContain('収益率：')
    })

    it('explains how the base price may exceed value even with a positive discount', () => {
      const valuation = { ...item, market, currency, comparison_quote_price: '99', current_value_per_share: '99.5',
        value_discount: '0.0050251256', value_upside: '0.0050505051' }
      const { items } = parseOpportunityView({ ...frame, market, items: [
        valuation,
        { ...valuation, assessment_id: 'second', ticker: 'YYYY', comparison_quote_price: '100', current_value_per_share: '100', value_discount: '0', value_upside: '0' },
      ] }, route)
      const { html, hint } = renderListWithHint(items)
      const [header, ...rows] = html.split('<li>')
      const control = 'aria-label="レポート一覧の説明"'
      expect(header.split(control)).toHaveLength(2)
      expect(header).toMatch(/<button type="button"[^>]+aria-label="レポート一覧の説明"/)
      expect(rows).toHaveLength(2)
      expect(rows.every(row => !row.includes(control))).toBe(true)
      expect(rows[0]).toContain(`基準価格 100.00 ${currency}`)
      expect(rows[0]).toContain('>0.5%</span>')
      expect(rows[1]).toContain('>0.0%</span>')
      expect(html).not.toContain('現地通貨、投資家の税・売買費用控除前')
      expect(html).not.toContain('見込配当')
      expect(hint).toContain('割安度＝（推定1株価値−比較価格）÷推定1株価値。比較価格（配当控除後価格）は、基準価格から見込配当（現行方式では現在価値）を引いた試算です。配当受取は条件付き。割安度がプラスでも、前提や反証次第で支持とは限りません。期末収益率や利益確率とは別です。')
      expect(hint).toContain('価格収益率：配当抜き、現地通貨、投資家の税・売買費用控除前')
      expect(hint).not.toContain('目盛りは一覧で共通')
      for (const label of ['割安を支持', '不支持', '判断保留']) expect(hint).toContain(`>${label}</span>`)
    })

    it.each([
      ['0.242593231', '24.3%'], ['-19.62195122', '-1,962.2%'],
      ['0.00049', '0.0%超'], ['-0.00049', '0.0%未満'],
      ['0.00000049', '0.0%超'], ['-0.00000049', '0.0%未満'],
      ['0', '0.0%'],
    ])('shows consistent precision for the discount and the separately labelled price gap (%s)', (fraction, rate) => {
      const adjusted = { ...item, market, currency, value_discount: fraction, value_upside: fraction }
      const { items } = parseOpportunityView({ ...frame, market, items: [adjusted] }, route)
      const list = renderToStaticMarkup(createElement(MemoryRouter, null,
        createElement(OpportunityList, { items, selected: null })))
      const detail = renderToStaticMarkup(createElement(OpportunityDetail, { item: items[0] }))
      expect(list.replace(/<[^>]*>/g, '')).toContain(`割安度${rate}`)
      expect(detail).toContain(`割安度（価値比）</dt><dd>${rate}</dd>`)
      expect(detail).toContain(`推定価値との差（比較価格比）</dt><dd>${rate}</dd>`)
    })

    it('pairs each return with its own probability, separate from the chance of a gain and model confidence', () => {
      const entry = {
        ...item, market, currency, probability_kind: 'subjective', probability_basis: '需要の仮定',
        expected_profit_per_share: '-2', expected_return: '-0.02', probability_of_gain: '0.8',
        scenarios: [
          { label: '好転', terminal_value: '105', distributions: '0', profit_per_share: '5', return_fraction: '0.05', price_return_fraction: '0.05', probability: '0.8' },
          { label: '低迷', terminal_value: '70', distributions: '0', profit_per_share: '-30', return_fraction: '-0.3', price_return_fraction: '-0.3', probability: '0.2' },
          { label: '横ばい', terminal_value: '100', distributions: '0', profit_per_share: '0', return_fraction: '0', price_return_fraction: '0', probability: '0' },
        ],
        model_assessments: [{ model_id: 'company_growth', strength: 0, confidence: 'low', summary: '横ばい' }],
      }
      const view = parseOpportunityView({ ...frame, market, items: [entry] }, route)
      const html = renderToStaticMarkup(createElement(OpportunityDetail, { item: view.items[0] }))
      expect(html).toContain('期待収益率（期間累計）</dt><dd>-2.0%</dd>')
      expect(html).toContain('利益となる確率（投資家の税・売買費用控除前、主観推定）</dt><dd>80.0%</dd>')
      expect(html).toContain('信頼度：低')
      const list = renderToStaticMarkup(createElement(MemoryRouter, null,
        createElement(OpportunityList, { items: view.items, selected: null })))
      expect(list).toContain('期待収益率（期間累計） -2.0%')
      expect(list).toContain('利益確率 80.0%（主観推定）')
      const chart = html.split('</figure>')[0]
      expect(chart).toContain('aria-label="1株価格損益の説明"')
      const rows = chart.split('</li>').slice(0, -1).map(row => row.replace(/(?:<[^>]*>)+/g, ' '))
      expect(rows[0]).toContain('好転 発生確率 80.0%')
      expect(rows[0]).toContain('5 ' + currency + '（5.0%）')
      expect(rows[1]).toContain('低迷 発生確率 20.0%')
      expect(rows[1]).toContain('-30 ' + currency + '（-30.0%）')
      expect(rows[2]).toContain('横ばい 発生確率 0.0%')
      expect(html.match(/発生確率/g)).toHaveLength(3)
    })

    it.each([
      ['0.00000049', '0.99999951', '-29.99998285', '-0.2999998285', '0.1%未満', '99.9%超'],
      ['0.99999951', '0.00000049', '4.99998285', '0.0499998285', '99.9%超', '0.1%未満'],
    ])('does not show rounded probabilities as impossible or certain (%s)', (
      gain, loss, expectedProfit, expectedReturn, gainLabel, lossLabel,
    ) => {
      const entry = {
        ...item, market, currency, probability_kind: 'subjective', probability_basis: '需要の仮定',
        expected_profit_per_share: expectedProfit, expected_return: expectedReturn, probability_of_gain: gain,
        scenarios: [
          { label: '好転', terminal_value: '105', distributions: '0', profit_per_share: '5', return_fraction: '0.05', price_return_fraction: '0.05', probability: gain },
          { label: '低迷', terminal_value: '70', distributions: '0', profit_per_share: '-30', return_fraction: '-0.3', price_return_fraction: '-0.3', probability: loss },
        ],
      }
      const view = parseOpportunityView({ ...frame, market, items: [entry] }, route)
      const html = renderToStaticMarkup(createElement(OpportunityDetail, { item: view.items[0] }))
      expect(html).toContain(`利益となる確率（投資家の税・売買費用控除前、主観推定）</dt><dd>${gainLabel}</dd>`)
      expect(html).toContain(`発生確率 ${gainLabel}</span>`)
      expect(html).toContain(`発生確率 ${lossLabel}</span>`)
      const list = renderToStaticMarkup(createElement(MemoryRouter, null,
        createElement(OpportunityList, { items: view.items, selected: null })))
      expect(list).toContain(`利益確率 ${gainLabel}（主観推定）`)
    })

    it('does not project a trade instruction as a valuation', () => {
      expect(() => parseOpportunityView({
        ...frame, market, items: [{ ...item, market, currency, conclusion: 'buy' }],
      }, route)).toThrow('Invalid opportunity view')
    })
  })

  it('starts with the company narrative and keeps the outcome chart and breakdown together', () => {
    const report: OpportunityItem = {
      ...item,
      report_context: {
        company_overview: 'メーカーに検査装置を売り、保守でも稼ぐ会社。',
        finance_and_growth: '保守の増収で営業利益が伸びた。',
        company_background: '1999年に創業し、検査から保守に事業を広げた。',
      },
      gi_effect: '設備投資の回復が受注に効く。',
      rationale: '既存機の保守収入が今の株価を支える。',
      scenarios: [item.scenarios[0], { ...item.scenarios[0], label: '分配を受け取る場合', terminal_value: '107', distributions: '3', price_return_fraction: '0.07' }],
      model_assessments: [{ model_id: 'company_growth', strength: 0, confidence: 'low', summary: '横ばい' }],
    }
    const html = renderToStaticMarkup(createElement(OpportunityDetail, { item: report }))
    const headings = [...html.matchAll(/<h3[^>]*>([^<]+)<\/h3>/g)].map(match => match[1])
    expect(headings.slice(0, 10)).toEqual([
      '企業概要', 'マクロ・業界', '財務と成長', '評価の概要', '条件別の1株価格損益（確率未設定）', '7モデルの評価', '見直す条件', '評価の根拠', '最大の反証', '出典',
    ])
    expect(html).toMatch(/メーカーに検査装置を売り[\s\S]*沿革・理念[\s\S]*1999年に創業[\s\S]*設備投資の回復[\s\S]*営業利益が伸びた[\s\S]*割安の判断は保留[\s\S]*100\.00 USD[\s\S]*125 USD[\s\S]*<figure[\s\S]*累計価格収益率（配当抜き・費用前）[\s\S]*10 USD（10\.0%）[\s\S]*<\/figure>[\s\S]*7モデルの評価[\s\S]*次の定期開示[\s\S]*今の株価を支える[\s\S]*需要が弱い場合/)
    expect(html).toMatch(/<\/figure><details class="type-body"><summary[^>]*>試算の内訳（1株・分配込み）<\/summary>[\s\S]*期間末価値 107 USD · 分配 3 USD[\s\S]*?<\/details>[\s\S]*最大の反証/)
    expect(html).toMatch(/企業概要<\/h3><a[^>]*href="#sources">出典へ<\/a>/)
    expect(html).toMatch(/7モデルの評価[\s\S]*<h3 class="type-heading">評価の根拠<\/h3><a[^>]*focus-visible:outline-ring[^>]*href="#countercase">反証へ<\/a><\/div><p[^>]*>既存機/)
    expect(html.match(/割安の判断は保留/g)).toHaveLength(1)
    expect(html).toMatch(/評価日 <time dateTime="2026-12-09">2026-12-09<\/time>[\s\S]*?企業概要[\s\S]*?マクロ・業界[\s\S]*?評価の概要[\s\S]*?期間末 <time dateTime="2027-12-09">2027-12-09<\/time>[\s\S]*?<dt>基準価格（1株）<\/dt>/)
    expect(html.match(/評価日 <time/g)).toHaveLength(1)
    expect(html.match(/期間末 <time/g)).toHaveLength(1)
    expect(html.match(/href="#countercase"/g)).toHaveLength(1)
    expect(html).toContain('id="countercase" tabindex="-1">最大の反証</h3>')
    expect(html.match(/需要が弱い場合/g)).toHaveLength(1)
    expect(html.match(/設備投資の回復/g)).toHaveLength(1)
    expect(html.match(/次の定期開示/g)).toHaveLength(1)
    const noMacro = renderToStaticMarkup(createElement(OpportunityDetail, { item: { ...report, gi_effect: null } }))
    expect(noMacro).not.toContain('マクロ・業界')
    const noBackground = renderToStaticMarkup(createElement(OpportunityDetail, { item: { ...report, report_context: { company_overview: '旧稿の概要', finance_and_growth: '旧稿の財務' } } }))
    expect(noBackground).toContain('旧稿の概要')
    expect(noBackground).not.toContain('沿革・理念')
    const oldWithMacro = renderToStaticMarkup(createElement(OpportunityDetail, { item: { ...report, report_context: undefined } }))
    expect(oldWithMacro).toMatch(/マクロ・業界[\s\S]*設備投資の回復[\s\S]*評価の概要[\s\S]*7モデルの評価[\s\S]*企業と評価/)
    expect(oldWithMacro.match(/今の株価を支える/g)).toHaveLength(1)
    const noScenarios = renderToStaticMarkup(createElement(OpportunityDetail, { item: { ...item, scenarios: [] } }))
    expect(noScenarios).not.toMatch(/累計収益率|試算の内訳/)
    expect(noScenarios).toMatch(/評価の概要[\s\S]*推定1株価値[\s\S]*企業と評価[\s\S]*原典の留保[\s\S]*見直す条件[\s\S]*最大の反証/)
    expect(noScenarios).toMatch(/企業と評価<\/h3><a[^>]*href="#sources">出典へ<\/a><a[^>]*href="#countercase">反証へ<\/a>/)
    expect(noScenarios).not.toContain('企業概要')
    expect(noScenarios).not.toContain('沿革・理念')
    expect(noScenarios.match(/原典の留保/g)).toHaveLength(1)
    const labelOnly = { ...report, evidence: [{ label: '資料名だけ' }], scenarios: [] }
    const withoutSourceLink = renderToStaticMarkup(createElement(OpportunityDetail, { item: labelOnly }))
    expect(withoutSourceLink).not.toContain('href="#sources"')
    expect(withoutSourceLink).toContain('href="#countercase"')
    const withoutJumps = renderToStaticMarkup(createElement(OpportunityDetail, { item: { ...labelOnly, countercase: ' ' } }))
    expect(withoutJumps).not.toMatch(/href="#(sources|countercase)"/)
  })

  it('keeps the two comparison measures visible and shares their explanation on demand', () => {
    const { html, hint } = renderDetailWithHint(item, '割安評価')
    expect(html).toContain('割安度（価値比）')
    expect(html).toContain('推定価値との差（比較価格比）')
    expect(html).toContain('aria-label="割安評価の説明"')
    expect(html).not.toContain('現行方式では現在価値')
    expect(hint).toContain('（推定1株価値−比較価格）÷推定1株価値')
    expect(hint).toContain('見込配当（現行方式では現在価値）')
    expect(hint).toContain('推定価値との差は比較価格に対する比率')
    expect(hint).not.toContain('期待損益・期待収益率：')
    const legacy = renderDetailWithHint({ ...item, comparison_quote_price: null }, '割安評価')
    expect(legacy.html).toContain('aria-label="割安評価の説明"')
    expect(legacy.hint).toContain('基準価格は評価に用いた当時の株価です。')
    expect(legacy.hint).not.toContain('推定1株価値−比較価格')
  })

  it('shows the original estimated value when only the comparison basis is unavailable', () => {
    // Retained TAP case: the source estimate and scenario outcomes exist, but
    // no comparison-share-price basis is known. No ratio can be inferred.
    const report: OpportunityItem = {
      ...item, market: 'US', currency: 'USD', ticker: 'TAP', share_class: 'B',
      quote_price: '37.76', current_value_per_share: '35.58',
      comparison_quote_price: null, value_discount: null, value_upside: null,
    }
    const { items } = parseOpportunityView({ ...frame, items: [report] }, 'us')
    const { html, hint } = renderDetailWithHint(items[0], '割安評価')
    expect(html).toContain('37.76 USD')
    expect(html).toContain('推定1株価値</dt><dd>35.58 USD</dd>')
    expect(html).toContain('比較未確認')
    expect(html).not.toMatch(/推定1株価値（配当抜き）|割安度（価値比）|推定価値との差|配当控除後価格/)
    expect(hint).toContain('分配の比較条件は未確認')
    expect(renderListWithHint(items).html).toContain('比較未確認')

    // Zero is itself an estimate. The absence of an estimate is not zero.
    const zero = renderDetailWithHint({ ...report, current_value_per_share: '0' }, '割安評価').html
    expect(zero).toContain('推定1株価値</dt><dd>0 USD</dd>')
    const unavailable = renderDetailWithHint({ ...report, current_value_per_share: null }, '割安評価')
    expect(unavailable.html).not.toContain('推定1株価値')
    expect(unavailable.html).toContain('比較未確認')
    expect(unavailable.hint).not.toContain('推定価値は当時の評価の記載額')
  })

  it('identifies the historical price used in a signed report without substituting a newer close', () => {
    // 6915: the 12/22 quote was 3,250; the later 12/25 close (3,355) would reverse
    // the 3,352.93 terminal-value scenario. The signed report must preserve its result.
    const report: OpportunityItem = { ...item, market: 'JP', currency: 'JPY', ticker: '6915',
      quote_date: '2026-12-22', as_of: '2026-12-23', horizon_end: '2027-06-30', quote_price: '3250',
      comparison_quote_price: '3094.37647585566685', current_value_per_share: '3176.55',
      value_discount: '0.02586879606627729769718719995', value_upside: '0.02655576164875357161596189583',
      scenarios: [{ label: '比較基準（配当受取なし）', terminal_value: '3352.93', distributions: '0',
        profit_per_share: '102.93', return_fraction: '0.03167076923076923076923076923', price_return_fraction: '0.03167076923076923076923076923' }],
    }
    const { html: list, hint: listHint } = renderListWithHint([report])
    const { html: detail, hint: detailHint } = renderDetailWithHint(report, '割安評価')
    const explanation = '基準価格は評価に用いた当時の株価です。表示値はこの価格での試算で、現在の株価では異なる場合があります。'
    expect(listHint).toContain(explanation)
    expect(detailHint).toContain(explanation)
    expect(detailHint).toContain('基準価格の日付：<time dateTime="2026-12-22">2026-12-22</time>')
    expect(listHint).not.toContain('2026-12-22')
    for (const html of [list, detail]) {
      expect(html).not.toContain(explanation)
      expect(html).toContain('3,250 JPY')
      expect(html).toContain('2.6%')
      expect(html).toContain('3.2%')
      expect(html).not.toContain('3,355 JPY')
      expect(html).toContain('評価日 <time dateTime="2026-12-23">2026-12-23</time>')
      expect(html).not.toContain('2026-12-22')
    }
  })

  it('does not repeat an identical price and evaluation date even in the detail hint', () => {
    const sameDate = parseOpportunityView({ ...frame, items: [{ ...item, quote_date: item.as_of }] }, 'us').items[0]
    const { html, hint } = renderDetailWithHint(sameDate, '割安評価')
    expect(html).toContain('評価日 <time dateTime="2026-12-09">2026-12-09</time>')
    expect(hint).not.toContain('基準価格の日付')
    expect(hint).not.toContain(sameDate.as_of)
    expect(hint).toContain('基準価格は評価に用いた当時の株価です。')
  })

  it('rejects incomplete authored report context without requiring it for existing reports', () => {
    const read = (context: unknown) =>
      parseOpportunityView({ ...frame, items: [{ ...item, report_context: context }] }, 'us').items[0]
    expect(read(undefined).report_context).toBeUndefined()
    const context = { company_overview: '検査装置を製造する。', finance_and_growth: '増収。' }
    expect(read(context).report_context).toEqual(context)
    expect(read({ ...context, company_background: '創業史。' }).report_context?.company_background).toBe('創業史。')
    expect(read({ ...context, company_background: null }).report_context?.company_background).toBeNull()
    expect(() => read({ ...context, company_background: '  ' })).toThrow('Invalid opportunity view')
    expect(() => read({ ...context, company_background: ['創業史。'] })).toThrow('Invalid opportunity view')
    expect(() => read({ company_overview: '検査装置を製造する。' })).toThrow('Invalid opportunity view')
    expect(() => read({ company_overview: ' ', finance_and_growth: '増収。' })).toThrow('Invalid opportunity view')
  })

  it.each(['company_name', 'sector'] as const)('accepts reviewed %s only as nonblank text when present', field => {
    const read = (value: unknown) =>
      parseOpportunityView({ ...frame, items: [{ ...item, [field]: value }] }, 'us').items[0]
    expect(read('Example')[field]).toBe('Example')
    expect(() => read('   ')).toThrow('Invalid opportunity view')
    expect(() => read(['Example'])).toThrow('Invalid opportunity view')
  })

  it.each([
    ['JP', 'JPY', '電気機器', '電気機器'],
    ['US', 'USD', '3674 Semiconductors & Related Devices', '電気機器'],
    ['US', 'USD', '2080 Beverages', '食料品'],
    ['US', 'USD', '2082 Malt Beverages', '食料品'],
    ['US', 'USD', '5331 Retail-Variety Stores', '小売業'],
    ['US', 'USD', '7372 Services-Prepackaged Software', '情報・通信業'],
    ['US', 'USD', 'Other', '未分類'],
    ['JP', 'JPY', 'その他', '未分類'],
    ['JP', 'JPY', '0', '未分類'],
    ['JP', 'JPY', '未分類', '未分類'],
    ['JP', 'JPY', undefined, '未分類'],
  ] as const)('keeps the %s sector control (%s, %s) separate from report navigation', (market, currency, sector, glyph) => {
    const entry = { ...item, market, currency, company_name: '架空企業', sector }
    const list = renderToStaticMarkup(createElement(MemoryRouter, null,
      createElement(OpportunityList, { items: [entry], selected: null })))
    const detail = renderToStaticMarkup(createElement(OpportunityDetail, { item: entry }))
    const reference = renderToStaticMarkup(createElement(SectorIcon, { ticker: item.ticker, sector: glyph }))
    const label = (sector ?? '未分類').replace('&', '&amp;')
    for (const html of [list, detail]) {
      expect(html).toContain(`aria-label="XXXX の業種：${label}"`)
      expect(html).toContain('aria-haspopup="dialog"')
      expect(html).toContain(reference.match(/<svg.*?<\/svg>/)![0])
      expect(html.indexOf('</button>')).toBeLessThan(html.indexOf('架空企業'))
    }
    expect(list.indexOf('</button>')).toBeLessThan(list.indexOf('<a '))
    expect(detail.indexOf('</button>')).toBeLessThan(detail.indexOf('role="heading"'))
  })

  it('distinguishes an unmapped SIC from a missing sector without changing the label', () => {
    function glyph(sector?: string | null) {
      const html = renderToStaticMarkup(createElement(SectorIcon, { ticker: item.ticker, sector }))
      expect(html).toContain(`aria-label="XXXX の業種：${sector?.trim() || '未分類'}"`)
      return html.match(/<svg.*?<\/svg>/)?.[0]
    }
    const tag = glyph('4213 Trucking, Except Local')
    expect(tag).toBeDefined()
    expect(tag).toBe(glyph('4700 Transportation Services'))
    expect(tag).not.toBe(glyph())
    expect(glyph(null)).toBe(glyph())
    expect(glyph('   ')).toBe(glyph())
    expect(tag).not.toBe(glyph('7372 Services-Prepackaged Software'))
  })

  it('uses the classification tag for DECK’s recorded sector without a SIC prefix', () => {
    const sector = 'Rubber & Plastics Footwear'
    const entry = { ...item, ticker: 'DECK', company_name: 'Deckers Outdoor', sector, primary_mic: 'XNYS' } satisfies OpportunityItem
    const identified = renderToStaticMarkup(createElement(SectorIcon, { ticker: entry.ticker, sector: '3021 ' + sector }))
    const namedTag = identified.match(/<svg.*?<\/svg>/)![0]
    const list = renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(MemoryRouter, null, createElement(OpportunityList, { items: [entry], selected: null }))))
    const detail = renderToStaticMarkup(createElement(OpportunityDetail, { item: entry }))
    for (const html of [list, detail]) {
      expect(html).toContain('aria-label="DECK の業種：Rubber &amp; Plastics Footwear"')
      expect(html).toContain('aria-haspopup="dialog"')
      expect(html).toContain(namedTag)
    }
  })

  it.each([
    ['AMAT', 'common', 'XNAS', 'NASDAQ'],
    ['BRK.B', 'B', 'XNYS', 'NYSE'],
    ['LODE', 'common', 'XASE', 'AMEX'],
    ['UUUU', 'common', 'XASE', 'AMEX'],
  ])('links the reviewed US listing without changing %s', (ticker, share_class, primary_mic, exchange) => {
    const saved = parseOpportunityView({ ...frame, items: [{ ...item, ticker, share_class, primary_mic }] }, 'us')
    const render = () => renderToStaticMarkup(createElement(OpportunityDetail, { item: saved.items[0] }))
    try {
      vi.stubGlobal('navigator', { userAgent: 'Windows' })
      expect(render()).toContain(`href="https://www.tradingview.com/chart/?symbol=${exchange}%3A${ticker}"`)
      vi.stubGlobal('navigator', { userAgent: 'Android' })
      expect(render()).toContain(`href="https://www.tradingview.com/symbols/${exchange}-${ticker}/"`)
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it.each([
    ['8035', 'jp', 'JP', 'JPY', null, 'TSE'],
    ['AMAT', 'us', 'US', 'USD', 'XNAS', 'NASDAQ'],
    ['BRK.B', 'us', 'US', 'USD', 'XNYS', 'NYSE'],
    ['LODE', 'us', 'US', 'USD', 'XASE', 'AMEX'],
  ] as const)('opens %s on Android independently of the report', (ticker, route, market, currency, primary_mic, exchange) => {
    vi.stubGlobal('navigator', { userAgent: 'Android' })
    try {
      const entry = { ...item, ticker, market, currency, primary_mic }
      const path = '/opportunities/' + route
      const { items } = parseOpportunityView({ ...frame, market, items: [entry] }, route)
      const html = renderToStaticMarkup(createElement(TooltipProvider, null,
        createElement(MemoryRouter, { initialEntries: [path] }, createElement(OpportunityList, { items, selected: null }))))
      const anchors = [...html.matchAll(/<a\b[^>]*>[\s\S]*?<\/a>/g)].map(m => m[0])
      expect(anchors).toHaveLength(2)
      expect(anchors[0]).toContain('href="' + path + '?assessment=' + entry.assessment_id + '"')
      expect(anchors[1]).toContain('href="https://www.tradingview.com/symbols/' + exchange + '-' + ticker + '/"')
      expect(anchors[1]).toContain('aria-label="' + ticker + ' の TradingView 銘柄ページを開く"')
      expect(anchors[0]).toMatch(/価格収益率（配当抜き） 基本：10\.0%[\s\S]*?pr-10"><span>基準価格/)
      expect(anchors[1]).toContain('absolute right-1 bottom-2')
      expect(anchors[1]).toContain('size-11 text-muted-foreground')
      expect(anchors[1]).toContain('focus-visible:outline-ring')
      expect(anchors[1]).toContain('<svg')
      expect(anchors[1]).toContain('target="_blank"')
      expect(anchors[1]).toContain('rel="noopener noreferrer"')
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('keeps the assessment but omits links for unmapped venues and ambiguous ticker aliases', () => {
    for (const entry of [
      { ticker: 'AMAT' },
      ...['ARCX', 'BATS', 'TXSE'].map(primary_mic => ({ ticker: 'XXXX', primary_mic })),
      { ticker: 'BRK-B', primary_mic: 'XNYS' },
    ]) {
      const saved = parseOpportunityView({ ...frame, items: [{ ...item, ...entry }] }, 'us')
      const list = renderToStaticMarkup(createElement(MemoryRouter, null, createElement(OpportunityList, { items: saved.items, selected: null })))
      expect(list).toContain('?assessment=assessment-synthetic')
      expect(list).not.toContain('tradingview.com')
      expect(list).not.toContain('pr-10')
      expect(renderToStaticMarkup(createElement(OpportunityDetail, { item: saved.items[0] }))).not.toContain('tradingview.com')
    }
  })

  it.each([['XNAS'], 'XXXX', 'XNAS ', 'constructor'].map(primary_mic => ({ primary_mic })))(
    'rejects a venue outside the published contract: $primary_mic', ({ primary_mic }) => {
      expect(() => parseOpportunityView({ ...frame, items: [{ ...item, primary_mic }] }, 'us'))
        .toThrow('Invalid opportunity view')
    },
  )

  it('rejects a US venue on a Japanese listing', () => {
    const jp = { ...item, market: 'JP', currency: 'JPY', ticker: '8035', primary_mic: 'XNAS' }
    expect(() => parseOpportunityView({ ...frame, market: 'JP', items: [jp] }, 'jp'))
      .toThrow('Invalid opportunity view')
  })

  it('links the Japanese report to its TradingView symbol page on Android', () => {
    vi.stubGlobal('navigator', { userAgent: 'Android' })
    try {
      const jp = { ...item, market: 'JP', currency: 'JPY', ticker: '130A' } as const
      const html = renderToStaticMarkup(createElement(OpportunityDetail, { item: jp }))
      const link = html.match(/<a\b[^>]*aria-label="130A の TradingView 銘柄ページを開く"[^>]*>[\s\S]*?<\/a>/)?.[0]
      expect(link).toBeDefined()
      expect(link).toContain('size-11 text-muted-foreground')
      expect(link).toContain('focus-visible:outline-ring')
      expect(link).toContain('href="https://www.tradingview.com/symbols/TSE-130A/"')
      expect(link).toContain('rel="noopener noreferrer" target="_blank"')
      expect(link).toContain('lucide-chart-no-axes-combined')
      expect(link?.replace(/<[^>]*>/g, '')).toBe('')
      expect(html).not.toContain('TradingViewの銘柄ページ')
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('links the public EDINET filing PDF from a Japanese opportunity report', () => {
    const url = 'https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100Z7NE.pdf'
    const jp = { ...item, market: 'JP', currency: 'JPY', ticker: '5078', evidence: [{ label: '半期報告書', public_url: url }] }
    const saved = parseOpportunityView({ ...frame, market: 'JP', items: [jp] }, 'jp')
    const html = renderToStaticMarkup(createElement(OpportunityDetail, { item: saved.items[0] }))
    expect(html).toContain('href="' + url + '"')
    expect(html).toContain('半期報告書')
  })

  it('links published MHLW evidence in Japanese reports and leaves other routes as text', () => {
    const origin = 'https://www.mhlw.go.jp'
    // These three distinct routes are present in the published 6538, 7043 and 7807 reports.
    const published = [
      { label: '一般職業紹介状況', public_url: origin + '/stf/newpage_77601.html' },
      { label: 'リスキリング助成見直し', public_url: origin + '/content/11800000/001687558.pdf' },
      { label: '福祉用具の貸与・販売選択制', public_url: origin + '/stf/seisakunitsuite/bunya/0000212398.html' },
    ]
    const other = { label: '総合案内', public_url: origin + '/index.html' }
    const jp = { ...item, market: 'JP', currency: 'JPY', ticker: '6538', evidence: [...published, other] }
    const saved = parseOpportunityView({ ...frame, market: 'JP', items: [jp] }, 'jp')
    const html = renderToStaticMarkup(createElement(OpportunityDetail, { item: saved.items[0] }))
    for (const { label, public_url } of published) {
      expect(publicOpportunityEvidence(public_url)).toBe(public_url)
      expect(html).toContain('href="' + public_url + '" rel="noreferrer noopener" target="_blank">' + label + '</a>')
    }
    expect(html).toContain('<li>総合案内</li>')
    const release = published[0].public_url
    for (const invalid of [other.public_url, release + '?view=all', release + '#page=2',
      release.replace('https:', 'http:'), release.replace('.jp/', '.jp:443/'),
      release.replace('www.', 'user@www.'), release.replace('mhlw.go.jp', 'mhlw.go.jp.example.com'),
      origin + '/content/11800000/001687558.xlsx', origin + '/stf/other/../newpage_77601.html',
      origin + '/stf/other/%2e%2e/newpage_77601.html']) {
      expect(publicOpportunityEvidence(invalid)).toBeUndefined()
    }
  })

  it('links the cited S&P Global PMI release but keeps other publisher pages as text', () => {
    const release = 'https://www.pmi.spglobal.com/Public/Home/PressRelease/60d8366918004bd8bcdeb51eae94f575'
    const entry = { ...item, evidence: [
      { label: '日本の製造業PMI（2024年2月分）', public_url: release },
      { label: '総合案内', public_url: 'https://www.pmi.spglobal.com/Public/Home/' },
    ] }
    const html = renderToStaticMarkup(createElement(OpportunityDetail, { item: entry }))
    expect(html).toContain(`href="${release}" rel="noreferrer noopener" target="_blank">日本の製造業PMI（2024年2月分）</a>`)
    expect(html).toContain('<li>総合案内</li>')
    for (const other of [release.toUpperCase(), release + '?view=all', release + '#details',
      release.replace('.com/', '.com:443/'), release.replace('60d8', '60D8')]) {
      expect(publicOpportunityEvidence(other)).toBeUndefined()
    }
  })

  it('links canonical Federal Register final and proposed documents, not alternate routes', () => {
    const origin = 'https://www.federalregister.gov'
    const published = [
      { label: 'CMS-0057-F 最終規則', public_url: `${origin}/documents/2024/02/08/2024-00895/medicare-and-medicaid-programs-patient-protection-and-affordable-care-act-advancing-interoperability` },
      { label: 'CMS-4214-P2 規則案', public_url: `${origin}/documents/2026/11/25/2026-23960/medicare-program-contract-year-2028-policy-and-technical-changes-to-the-medicare-advantage-program` },
    ]
    const shorter = { label: '短縮URL', public_url: `${origin}/d/2026-23960` }
    const alternate = { label: '別の表示URL', public_url: `${origin}/documents/full_text/html/2026/11/25/2026-23960.html` }
    const saved = parseOpportunityView({ ...frame, items: [{ ...item, evidence: [...published, shorter, alternate] }] }, 'us')
    const html = renderToStaticMarkup(createElement(OpportunityDetail, { item: saved.items[0] }))
    for (const { label, public_url } of published) {
      expect(html).toContain(`href="${public_url}" rel="noreferrer noopener" target="_blank">${label}</a>`)
    }
    for (const { label, public_url } of [shorter, alternate]) {
      expect(html).toContain(`<li>${label}</li>`)
      expect(html).not.toContain(`href="${public_url}"`)
    }
    const canonical = published[1].public_url
    for (const invalid of [canonical + '?view=full', canonical + '#p-1', canonical + '/',
      canonical.replace('https:', 'http:'), canonical.replace('.gov/', '.gov:443/'),
      canonical.replace('www.', 'user@www.'), canonical.replace('www.', 'public-inspection.')]) {
      expect(publicOpportunityEvidence(invalid)).toBeUndefined()
    }
  })

  it('links only canonical archived Census advance retail release PDFs', () => {
    const directory = 'https://www2.census.gov/retail/releases/historical/marts'
    const october = directory + '/adv2610.pdf'
    const september = directory + '/adv2609.pdf'
    const spreadsheet = directory + '/rs2609.xlsx'
    const evidence = [
      { label: '10月小売速報 表2', public_url: october },
      { label: '9月小売速報', public_url: september },
      { label: '他の資料', public_url: spreadsheet },
    ]
    const saved = parseOpportunityView({ ...frame, items: [{ ...item, evidence }] }, 'us')
    const html = renderToStaticMarkup(createElement(OpportunityDetail, { item: saved.items[0] }))
    expect(html).toContain('href="' + october + '" rel="noreferrer noopener" target="_blank">10月小売速報 表2</a>')
    expect(html).toContain('href="' + september + '"')
    expect(html).toContain('<li>他の資料</li>')
    for (const invalid of [spreadsheet, directory + '/adv2613.pdf', directory + '/other/../adv2610.pdf',
      october + '?format=pdf', october + '#page=5', october + '?', october + '#',
      october.replace('.gov/', '.gov:443/'), october.replace('www2.', 'user@www2.'),
      october.replace('www2.', 'www.'), 'https://www.census.gov/retail/marts/www/marts_current.pdf']) {
      expect(publicOpportunityEvidence(invalid)).toBeUndefined()
    }
  })

  it('shows the two current-value ratios independently of the forward return', () => {
    const assessed = {
      ...item, quote_price: '80', comparison_quote_price: '80', current_value_per_share: '100', value_discount: '0.20',
      value_upside: '0.25', expected_return: null, scenarios: [],
    }
    const render = (value: unknown) => renderToStaticMarkup(createElement(OpportunityDetail, {
      item: parseOpportunityView({ ...frame, items: [value] }, 'us').items[0],
    }))
    const html = render(assessed)
    expect(html).toContain('割安度（価値比）</dt><dd>20.0%</dd>')
    expect(html).toContain('推定価値との差（比較価格比）</dt><dd>25.0%</dd>')
    expect(render({ ...assessed, current_value_per_share: '0', value_discount: null, value_upside: '-1' }))
      .toContain('推定価値との差（比較価格比）</dt><dd>-100.0%</dd>')
    expect(html).not.toMatch(/期待収益率|<figure/)
    const unestimated = render({ ...assessed, current_value_per_share: null, value_discount: null, value_upside: null })
    expect(unestimated.match(/未算出/g)).toHaveLength(1)
    expect(unestimated).toContain('推定1株価値（配当抜き）</dt><dd><span class="type-meta font-normal text-muted-foreground">未算出</span></dd>')
    expect(render({ ...assessed, value_upside: null })).not.toContain('推定価値との差')
    expect(() => render({ ...assessed, value_upside: 0.25 })).toThrow('Invalid opportunity view')
    expect(() => render({ ...assessed, value_upside: undefined })).toThrow('Invalid opportunity view')
  })

  it('identifies a two-year return including distributions as cumulative on list and report', () => {
    const assessment: OpportunityItem = { ...item, horizon_end: '2028-12-09', expected_profit_per_share: '16', expected_return: '0.16',
      probability_of_gain: '1', probability_kind: 'subjective', probability_basis: '仮定を固定した例。',
      scenarios: [{ label: '基本', terminal_value: '110', distributions: '6', profit_per_share: '16', return_fraction: '0.16', price_return_fraction: '0.1', probability: '1' }],
    }
    const { html: list, hint } = renderListWithHint([assessment])
    const { html: detail, hint: detailHint } = renderDetailWithHint(assessment, '割安評価')
    expect(detailHint.match(/期待損益・期待収益率：現地通貨、投資家の税・売買費用控除前。/g)).toHaveLength(1)
    expect(detail).not.toContain('期待損益・期待収益率：')
    expect(hint.match(/収益率・利益確率：現地通貨、投資家の税・売買費用控除前/g)).toHaveLength(1)
    expect(list).not.toContain('現地通貨、投資家の税・売買費用控除前')
    expect(list).toContain('期待収益率（期間累計・分配込み） 16.0%')
    expect(list).toContain('価格収益率（配当抜き） 基本：10.0%')
    expect(detail).toContain('期待収益率（期間累計・分配込み）</dt><dd>16.0%</dd>')
    expect(detail).toContain('利益となる確率（分配込み、投資家の税・売買費用控除前、主観推定）</dt><dd>100.0%</dd>')
    expect(detail).toContain('累計価格収益率（配当抜き・費用前）</p>')
    expect(detail).toContain('aria-label="1株価格損益の説明"')
    expect(detail).toMatch(/発生確率 100\.0%[\s\S]*10 USD（10\.0%）[\s\S]*<details[\s\S]*期間末価値 110 USD · 分配 6 USD[\s\S]*分配込みの損益 16 USD（16\.0%）[\s\S]*仮定を固定した例。/)
    expect(detail).not.toContain('確率未設定')
  })

  it.each([
    ['no distributions', [0, 0, 0]],
    ['distributions in every case', [2, 2, 2]],
    ['distributions in some later cases', [0, 2, 2]],
    ['distributions in some earlier cases', [2, 2, 0]],
  ] as const)('uses the same price-only chart for %s', (_, distributions) => {
    const scenarios = [-10, 10, 30].map((gain, index) => {
      const cash = distributions[index]
      return { label: index === 0 ? '税引後の平常現金' : '条件' + (index + 1), terminal_value: String(100 + gain), distributions: String(cash),
        profit_per_share: String(gain + cash), return_fraction: String((gain + cash) / 100), price_return_fraction: String(gain / 100) }
    })
    const report = { ...item, scenarios }
    const detail = renderToStaticMarkup(createElement(OpportunityDetail, { item: report }))
    const { html: list, hint } = renderListWithHint([report])
    const captionMarkup = detail.match(/<figcaption\b[^>]*>[\s\S]*?<\/figcaption>/)?.[0]
    expect(captionMarkup).toContain('累計価格収益率（配当抜き・費用前）</p>')
    expect(captionMarkup).toContain('aria-label="1株価格損益の説明"')
    expect(captionMarkup).not.toContain('現地通貨、投資家の税・売買費用控除前')
    const { hint: scenarioHint } = renderDetailWithHint(report, '1株価格損益')
    expect(scenarioHint).toContain('基準価格から期間末価値までの値動き。累計価格収益率（配当抜き・費用前）：現地通貨、投資家の税・売買費用控除前。目盛りは銘柄別で中央0.0%です。')
    const chart = detail.split('</figure>')[0]
    expect(chart).toContain('-10 USD（-10.0%）')
    expect(chart).toContain('10 USD（10.0%）')
    expect(chart).toContain('30 USD（30.0%）')
    expect(chart.match(/fill-profit/g)).toHaveLength(2)
    expect(chart.match(/fill-loss/g)).toHaveLength(1)
    expect(detail).toContain('税引後の平常現金')
    const breakdown = detail.match(/<details class="type-body">[\s\S]*?<\/details>/)?.[0]
    expect(breakdown).toContain(distributions.some(cash => cash > 0)
      ? '試算の内訳（1株・分配込み）</summary>' : '試算の内訳（1株）</summary>')
    for (const condition of scenarios) {
      expect(breakdown).toContain('期間末価値 ' + condition.terminal_value + ' USD · 分配 ' + condition.distributions + ' USD')
      if (Number(condition.distributions) > 0) {
        expect(breakdown).toContain('分配込みの損益 ' + condition.profit_per_share + ' USD')
      }
    }
    expect(list).toContain('<span class="sr-only">条件別価格収益率（配当抜き・累計の最小・最大） 税引後の平常現金：-10.0%')
    expect(list).not.toContain('一部の条件は分配込み')
    expect(hint).toContain('価格収益率：配当抜き、現地通貨、投資家の税・売買費用控除前')
  })

  it('keeps the price loss separate from a conditional distribution gain and the adjusted comparison', () => {
    // Same economics as the engine's signed-quote, dividend-adjusted comparison fixture.
    const scenarios = [
      { label: '分配を受け取る場合', terminal_value: '96', distributions: '6',
        profit_per_share: '2', return_fraction: '0.02', price_return_fraction: '-0.04' },
      { label: '分配なしの場合', terminal_value: '96', distributions: '0',
        profit_per_share: '-4', return_fraction: '-0.04', price_return_fraction: '-0.04' },
    ]
    const render = (entry: OpportunityItem) => renderToStaticMarkup(createElement(OpportunityDetail, { item: entry }))
    const report = { ...item, comparison_quote_price: '95', current_value_per_share: '120',
      value_discount: '0.2083333333333333333333333333', value_upside: '0.2631578947368421052631578947', scenarios }
    const noDistributions = render({ ...report, scenarios: scenarios.map(s => ({ ...s, distributions: '0',
      profit_per_share: '-4', return_fraction: s.price_return_fraction })) })
    const detail = render(report)
    const chart = detail.match(/<figure\b[\s\S]*?<\/figure>/)?.[0] ?? ''
    expect(chart).toContain('分配を受け取る場合')
    expect(chart).toContain('分配なしの場合')
    expect(chart.match(/-4 USD（-4\.0%）/g)).toHaveLength(1)
    expect(chart).not.toMatch(/2 USD（2\.0%）|1\.1%|利益確率|発生確率/)
    expect(noDistributions.match(/<figure\b[\s\S]*?<\/figure>/)?.[0].match(/-4 USD（-4\.0%）/g)).toHaveLength(2)
    expect(detail).toContain('試算の内訳（1株・分配込み）</summary>')
    expect(detail).toContain('分配込みの損益 2 USD（2.0%）')
    expect(noDistributions).toContain('試算の内訳（1株）</summary>')
    expect(noDistributions).not.toContain('分配込みの損益')
    expect(render({ ...report, probability_basis: '条件別の仮定。' })).toContain('試算の内訳（1株・分配込み）・確率の根拠</summary>')
  })

  it('shares one price-only bar for distinct unweighted distribution cases and retains every detail', () => {
    const normal = { terminal_value: '110', price_return_fraction: '0.1' }
    const scenarios = [
      { ...normal, label: '通常・配当受取なし', distributions: '0', profit_per_share: '10', return_fraction: '0.1' },
      { label: '弱需要', terminal_value: '80', price_return_fraction: '-0.2', distributions: '0', profit_per_share: '-20', return_fraction: '-0.2' },
      { ...normal, label: '通常・予想配当5', distributions: '5', profit_per_share: '15', return_fraction: '0.15' },
      { ...normal, label: '通常・特別配当8', distributions: '8', profit_per_share: '18', return_fraction: '0.18' },
    ]
    const report = { ...item, scenarios }
    const html = renderToStaticMarkup(createElement(OpportunityDetail, { item: report }))
    const chart = html.split('</figure>')[0]
    expect(chart.match(/fill-profit/g)).toHaveLength(1)
    expect(chart.match(/fill-loss/g)).toHaveLength(1)
    expect(chart.match(/10 USD（10\.0%）/g)).toHaveLength(1)
    for (const scenario of scenarios) expect(chart).toContain(scenario.label)
    expect(chart).toContain('role="list" aria-label="同じ価格試算の条件"')
    expect(chart.match(/role="listitem"/g)).toHaveLength(3)
    const details = html.match(/<details class="type-body">[\s\S]*?<\/details>/)?.[0] ?? ''
    expect([...details.matchAll(/<h4 class="font-medium">([^<]+)<\/h4>/g)].map(([, label]) => label)).toEqual(scenarios.map(s => s.label))
    expect(details).toContain('分配込みの損益 15 USD（15.0%）')
    expect(details).toContain('分配込みの損益 18 USD（18.0%）')
    expect(renderDetailWithHint(report, '1株価格損益').hint).toContain('条件が同じとは限りません。')
  })

  it('does not share price bars if probabilities, labels, or price-only values distinguish the scenarios', () => {
    const first = { label: '通常', terminal_value: '110', distributions: '0', profit_per_share: '10', return_fraction: '0.1', price_return_fraction: '0.1' }
    const second = { ...first, label: '配当受領', distributions: '5', profit_per_share: '15', return_fraction: '0.15' }
    const chart = (scenarios: OpportunityItem['scenarios']) => renderToStaticMarkup(createElement(OpportunityDetail, {
      item: { ...item, scenarios },
    })).split('</figure>')[0]
    for (const cases of [
      [{ ...first, probability: '0.5' }, { ...second, probability: '0.5' }],
      [first, { ...second, label: first.label }],
      [first, { ...second, price_return_fraction: '0.10001' }],
      [first, { ...second, terminal_value: '110.001' }],
      [first, { ...first, label: '別の事業条件', distributions: '0.0' }],
    ]) expect(chart(cases).match(/fill-profit/g)).toHaveLength(2)
    expect(chart([{ ...first, probability: '0.5' }, { ...second, probability: '0.5' }]).match(/発生確率/g)).toHaveLength(2)
  })

  it.each([['JP', 'JPY'], ['US', 'USD']] as const)('compares %s conditional returns around zero without implying probabilities', (market, currency) => {
    const render = (profits: number[]) => renderToStaticMarkup(createElement(OpportunityDetail, { item: {
      ...item, market, currency, scenarios: profits.map(profit => ({
        label: '条件' + profit, terminal_value: String(100 + profit), distributions: '0',
        profit_per_share: String(profit), return_fraction: String(profit / 100), price_return_fraction: String(profit / 100),
      })),
    } }))
    const html = render([-10, 0, 20])
    expect(html).toContain('条件別の1株価格損益（確率未設定）</h3>')
    expect(html).toContain('累計価格収益率（配当抜き・費用前）</p>')
    expect(html).toContain('aria-label="1株価格損益の説明"')
    expect(html).not.toContain('分配込みの')
    expect(html.match(/確率/g)).toHaveLength(1)
    expect(html).not.toMatch(/期待収益率|利益となる確率|発生確率|勝率/)
    const values = [...html.matchAll(/<span class="ms-auto font-semibold">([^<]+)<\/span>/g)].map(([, value]) => value)
    expect(values).toEqual([`-10 ${currency}（-10.0%）`, `0 ${currency}（0.0%）`, `20 ${currency}（20.0%）`])
    expect(html).toContain('width="25" x="25"')
    expect(html).toContain(`20 ${currency}（20.0%）`)
    expect(html).toContain('width="50" x="50"')
    expect(html.match(/<line[^>]*x1="50"/g)).toHaveLength(3)
    const flat = render([0])
    expect(flat).toContain(`0 ${currency}（0.0%）`)
    expect(flat).not.toMatch(/NaN|Infinity|fill-profit|fill-loss/)
  })

  it.each([
    ['JP', 'JPY', '東京エレクトロン', '8035', 'TSE'],
    ['US', 'USD', 'A & B <Holdings>', 'BRK.B', 'NYSE'],
  ] as const)('names a %s issuer without replacing the code, class or chart target', (market, currency, company_name, ticker, exchange) => {
    const entry = { ...item, market, currency, ticker, company_name, primary_mic: market === 'US' ? 'XNYS' as const : null }
    const name = market === 'JP' ? company_name : 'A &amp; B &lt;Holdings&gt;'
    const list = renderToStaticMarkup(createElement(TooltipProvider, null, createElement(MemoryRouter, null,
      createElement(OpportunityList, { items: [entry], selected: entry.assessment_id }))))
    expect(list).toContain(`symbol=${exchange}%3A${ticker}`)
    const detail = renderToStaticMarkup(createElement(OpportunityDetail, { item: entry, shareClass: '普通株' }))
    expect(list).toContain('aria-current="page"')
    expect(list).toContain(`>${name}</span><span>${ticker} · 普通株</span>`)
    expect(detail).toContain(`>${name} · ${ticker} · 普通株<`)
    expect(detail).toContain(`symbol=${exchange}%3A${ticker}`)
  })

  it('identifies the probability basis of each expected return independently of the other entries', () => {
    const weighted = {
      ...item, expected_return: '0.1', expected_profit_per_share: '10', probability_of_gain: '1',
      scenarios: [{ ...item.scenarios[0], probability: '1' }],
    }
    const subjective = { ...weighted, probability_kind: 'subjective', probability_basis: '仮定' }
    const observed = { ...weighted, assessment_id: 'second', ticker: 'YYYY', probability_kind: 'observed' as const, probability_basis: '実測' }
    const unweighted = { ...item, assessment_id: 'third', ticker: 'ZZZZ' }
    const render = (entries: unknown[]) => {
      const { items } = parseOpportunityView({ ...frame, items: entries }, 'us')
      return renderToStaticMarkup(createElement(MemoryRouter, null, createElement(OpportunityList, { items, selected: null })))
    }
    const rows = render([subjective, observed, unweighted]).split('<li>').slice(1)
    for (const row of rows.slice(0, 2)) expect(row).toContain('期待収益率（期間累計） 10.0%')
    expect(rows[0]).toContain('利益確率 100.0%（主観推定）')
    expect(rows[1]).toContain('利益確率 100.0%（観測）')
    expect(rows[2]).not.toMatch(/期待収益率|確率/)
    const secondEstimate = { ...subjective, assessment_id: 'fourth', ticker: 'WWWW' }
    expect(render([subjective, secondEstimate, unweighted]).match(/利益確率 100\.0%（主観推定）/g)).toHaveLength(2)
    expect(render([observed])).toContain('利益確率 100.0%（観測）')
    const missing = { ...observed, probability_of_gain: null }
    expect(render([missing])).toContain('確率：観測')
    for (const entry of [missing, unweighted]) {
      const { html, hint } = renderListWithHint([entry])
      expect(html).not.toMatch(/利益確率|現地通貨、投資家の税・売買費用控除前/)
      expect(hint).toContain('価格収益率：配当抜き、現地通貨、投資家の税・売買費用控除前')
      expect(hint).not.toContain('期待収益率・利益確率')
    }
  })

  it('keeps a touch-sized closed scenario disclosure and names only available probability basis', () => {
    const render = (report: OpportunityItem) => renderToStaticMarkup(createElement(OpportunityDetail, { item: report }))
    const summaryClass = (html: string) => html.match(/<details class="type-body"><summary class="([^"]+)">試算の内訳（1株）/)?.[1]
    const hasTouchTarget = (html: string) => {
      expect(summaryClass(html)?.split(' ')).toEqual(expect.arrayContaining(['min-h-[44px]', 'min-w-[44px]']))
      expect(summaryClass(html)).toContain('focus-visible:outline-ring')
    }
    for (const [kind, basis] of [['subjective', '基本ケースの仮定。'], ['observed', '観測した同じ条件の頻度。']] as const) {
      const html = render({
        ...item, scenarios: [{ ...item.scenarios[0], probability: '1' }],
        probability_kind: kind, probability_basis: basis, probability_of_gain: '1',
      })
      expect(html).toMatch(/<\/figure><details class="type-body"><summary[^>]*>試算の内訳（1株）・確率の根拠<\/summary>/)
      expect(html).toContain(`確率の根拠：${basis}`)
      hasTouchTarget(html)
    }
    const unweighted = render(item)
    expect(unweighted).toMatch(/<details class="type-body"><summary[^>]*>試算の内訳（1株）<\/summary>/)
    expect(unweighted).not.toContain('確率の根拠')
    hasTouchTarget(unweighted)
    expect(render({ ...item, scenarios: [] })).not.toContain('試算の内訳')
  })

  it('distinguishes conclusions by shape and accessible text, independently of the discount or probability', () => {
    const items = (['supported', 'not_supported', 'undetermined'] as const).map((conclusion, index) => ({
      ...item, assessment_id: conclusion, conclusion, scenarios: [], current_value_per_share: index === 0 ? '100' : null,
      value_discount: index === 0 ? '0' : null, value_upside: index === 0 ? '0' : null,
    }))
    const html = renderToStaticMarkup(createElement(MemoryRouter, null, createElement(OpportunityList, { items, selected: null })))
    const rows = html.split('<li>').slice(1)
    expect(rows).toHaveLength(3)
    expect(rows[0]).toContain('type-heading text-foreground">0.0%</span>')
    expect(rows[0]).toMatch(/lucide-circle-check[^>]*aria-hidden="true"[\s\S]*class="sr-only">割安の根拠あり<[\s\S]*>0\.0%<\//)
    expect(rows[1]).toMatch(/lucide-circle-x[\s\S]*class="sr-only">割安の仮説を支持せず<[\s\S]*>未算出</)
    expect(rows[2]).toMatch(/lucide-circle-question-mark[\s\S]*class="sr-only">割安の判断は保留<[\s\S]*>未算出</)
    expect(rows[2]).not.toMatch(/\b0(?:\.0)?%|中立/)
    expect(html).not.toMatch(/勝率|期待収益率|信頼度|条件別累計収益率|投資家の税・売買費用控除前|NaN|Infinity/)
  })

  it('changes only the active link when comparing candidates on the same scale', () => {
    const items = ['first', 'second'].map((assessment_id, i) => ({
      ...item, assessment_id, ticker: i ? 'BBB' : 'AAA',
      scenarios: [item.scenarios[0], { ...item.scenarios[0], profit_per_share: '-20', terminal_value: '80', return_fraction: '-0.2', price_return_fraction: '-0.2' }],
    }))
    const list = (selected: string | null) => renderToStaticMarkup(createElement(MemoryRouter, null,
      createElement(OpportunityList, { items, selected })))
    const initial = list(null)
    for (const { assessment_id } of items) {
      const current = list(assessment_id)
      const rows = current.split('<li>').slice(1)
      expect(rows.filter(row => row.includes('aria-current="page"')).map(row => row.match(/id="candidate-([^"]+)"/)?.[1]))
        .toEqual([assessment_id])
      expect(current.replace(' aria-current="page"', '')).toEqual(initial)
    }
  })

  it('does not round distinct gains and losses to zero in report or list labels', () => {
    const entry = {
      ...item, quote_price: '100', expected_return: '0.00000001',
      expected_profit_per_share: '0.000001', probability_of_gain: '1',
      probability_kind: 'subjective', probability_basis: '比較用の仮定',
      scenarios: [
        { label: '僅かな損失', terminal_value: '99.999999', distributions: '0',
          profit_per_share: '-0.000001', return_fraction: '-0.00000001', price_return_fraction: '-0.00000001', probability: '0' },
        { label: '僅かな利益', terminal_value: '100.000001', distributions: '0',
          profit_per_share: '0.000001', return_fraction: '0.00000001', price_return_fraction: '0.00000001', probability: '1' },
      ],
    }
    const { items } = parseOpportunityView({ ...frame, items: [entry] }, 'us')
    const list = renderToStaticMarkup(createElement(MemoryRouter, null, createElement(OpportunityList, { items, selected: null })))
    const report = renderToStaticMarkup(createElement(OpportunityDetail, { item: items[0] }))
    expect(list).toContain('僅かな損失：0.0%未満')
    expect(list).toContain('僅かな利益：0.0%超')
    expect(list).toContain('期待収益率（期間累計） 0.0%超')
    // ごく小さい利益での100.0%も、費用を引いた後の確率ではない。
    expect(list).toContain('利益確率 100.0%（主観推定）')
    expect(list).not.toContain('現地通貨、投資家の税・売買費用控除前')
    expect(report).toContain('利益となる確率（投資家の税・売買費用控除前、主観推定）</dt><dd>100.0%</dd>')
    expect(report).toContain('0.01 USD未満の損失（0.0%未満）')
    expect(report).toContain('0.01 USD未満の利益（0.0%超）')
    expect(report).toContain('期待収益率（期間累計）</dt><dd>0.0%超</dd>')
  })

  it('plots only authored return ranges, on a common scale centered at zero', () => {
    const inputs = [[-25, 25], [10, 50], [-50, -10], [0, 0], [], [100]]
    const items = inputs.map((returns, i) => ({
      ...item, assessment_id: String(i), horizon_end: i === 1 ? '2027-03-09' : item.horizon_end, scenarios: returns.map(percent => ({
        ...item.scenarios[0], terminal_value: String(100 + percent), profit_per_share: String(percent),
        return_fraction: String(percent / 100), price_return_fraction: String(percent / 100),
      })),
    }))
    const { html, hint } = renderListWithHint(items)
    expect(html).toContain('>条件別累計価格収益率（配当抜き）</')
    expect(html).not.toMatch(/実際の上下限|目盛りは共通|試算期間|期間末|2027-03-09|現地通貨、投資家の税・売買費用控除前/)
    expect(hint.split('<p>棒は条件別累計価格収益率（配当抜き）の最小・最大で、実際の上下限ではありません。目盛りは共通（中央0.0%）。試算期間は銘柄によって異なります。詳細で確認できます。</p>')).toHaveLength(2)
    expect(hint).toContain('価格収益率：配当抜き、現地通貨、投資家の税・売買費用控除前')
    expect(html.match(/条件別価格収益率（配当抜き・累計の最小・最大）/g)).toHaveLength(3)
    expect([...html.matchAll(/<line [^>]*x1="(\d+)" x2="(\d+)"/g)].map(m => m.slice(1)))
      .toEqual([['25', '75'], ['60', '100'], ['0', '40']])
    expect(html.match(/d="M50 0v12"/g)).toHaveLength(3)
    expect(html.replace(/<!--.*?-->/g, '')).toContain('全2条件で同じ価格収益率（配当抜き） 0.0%')
    expect(html).not.toMatch(/期待収益率|勝率|NaN|Infinity/)
  })

  it('keeps exact terminal-price ranges independent of input order and decimal rounding', () => {
    const low = { ...item.scenarios[0], label: '境界直下',
      terminal_value: '112.349999999999999999', profit_per_share: '12.349999999999999999',
      return_fraction: '0.12349999999999999999', price_return_fraction: '0.12349999999999999999' }
    const high = { ...item.scenarios[0], label: '丸め境界',
      terminal_value: '112.35', profit_per_share: '12.35', return_fraction: '0.1235', price_return_fraction: '0.1235' }
    // This pair collapses under Number but not the published decimal values or their labels.
    expect(Number(low.price_return_fraction)).toBe(Number(high.price_return_fraction))
    for (const ordered of [[low, high], [high, low]]) {
      for (const weighted of [false, true]) {
        const entry: OpportunityItem = { ...item,
          scenarios: ordered.map(row => ({ ...row, probability: weighted ? '0.5' : null })),
          expected_profit_per_share: weighted ? '12.3499999999999999995' : null,
          expected_return: weighted ? '0.123499999999999999995' : null,
          probability_kind: weighted ? 'subjective' : null,
          probability_basis: weighted ? '同じ重みの合成条件' : null,
          probability_of_gain: weighted ? '1' : null,
        }
        const { items } = parseOpportunityView({ ...frame, items: [entry] }, 'us')
        const { html } = renderListWithHint(items)
        expect(html).toContain('条件別価格収益率（配当抜き・累計の最小・最大） 境界直下：12.3% ／ 丸め境界：12.4%')
        expect(html).not.toContain('全2条件で同じ価格収益率')
        const detail = renderToStaticMarkup(createElement(OpportunityDetail, { item: items[0] }))
        expect(detail).toContain('12.3%')
        expect(detail).toContain('12.4%')
      }
    }
    const almost = { ...low, label: '同じ表示桁の別条件',
      terminal_value: '112.349999999999999998', profit_per_share: '12.349999999999999998',
      return_fraction: '0.12349999999999999998', price_return_fraction: '0.12349999999999999998' }
    const sameRounded = renderListWithHint([{ ...item, scenarios: [low, almost] }]).html
    expect(sameRounded).toContain('同じ表示桁の別条件：12.3% ／ 境界直下：12.3%')
    expect(sameRounded).not.toContain('全2条件で同じ価格収益率')
    const small = (value: '9' | '10', rate: string, profit: string) => ({ ...item.scenarios[0],
      label: value, terminal_value: value, profit_per_share: profit, return_fraction: rate, price_return_fraction: rate })
    const integerOrder = renderListWithHint([{ ...item, scenarios: [small('10', '-0.9', '-90'), small('9', '-0.91', '-91')] }]).html
    expect(integerOrder).toContain('9：-91.0% ／ 10：-90.0%')
  })

  it('uses the same market range scale after searching, including the excluded extremes', () => {
    const entries = [
      // Sector text is the report's original classification, not a macro exposure map.
      { ...item, assessment_id: 'smaller', ticker: 'AAA', company_name: '検索対象', sector: '2833 Medicinal Chemicals & Botanical Products', conclusion: 'supported' as const },
      { ...item, assessment_id: 'larger', ticker: 'BBB', sector: '7372 Services-Prepackaged Software' },
    ].map((entry, index) => ({
      ...entry, scenarios: [-(index + 1) * 20, (index + 1) * 20].map(percent => ({
        ...item.scenarios[0], terminal_value: String(100 + percent), profit_per_share: String(percent),
        return_fraction: String(percent / 100), price_return_fraction: String(percent / 100),
      })),
    }))
    const render = (search: string) => renderToStaticMarkup(createElement(MemoryRouter, {
      initialEntries: ['/opportunities/us' + search],
    }, createElement(OpportunityList, { items: entries, selected: null })))
    const line = (html: string) => [...html.matchAll(/<line [^>]*x1="([^"]+)" x2="([^"]+)"/g)].map(match => match.slice(1))
    const complete = render('')
    const filtered = render('?q=aaa')
    expect(line(complete)).toEqual([['25', '75'], ['0', '100']])
    expect(line(filtered)).toEqual([['25', '75']])
    expect(filtered).toContain('href="/opportunities/us?q=aaa&amp;assessment=smaller"')
    expect(filtered).not.toContain('id="candidate-larger"')
    const supportedOnly = render('?conclusion=supported')
    expect(line(supportedOnly)).toEqual([['25', '75']])
    expect(supportedOnly).toContain('href="/opportunities/us?conclusion=supported&amp;assessment=smaller"')
    expect(supportedOnly).not.toContain('id="candidate-larger"')
    const searched = render('?q=aaa&conclusion=supported')
    expect(searched).toContain('href="/opportunities/us?q=aaa&amp;conclusion=supported&amp;assessment=smaller"')
    expect(line(searched)).toEqual([['25', '75']])
    const industry = render('?q=MEDICINAL&conclusion=supported')
    expect(line(industry)).toEqual([['25', '75']])
    expect(industry).toContain('href="/opportunities/us?q=MEDICINAL&amp;conclusion=supported&amp;assessment=smaller"')
    expect(industry).not.toContain('id="candidate-larger"')
    expect(render('?ticker=2833')).not.toContain('id="candidate-smaller"')
    expect(render('?conclusion=unknown')).toContain('id="candidate-larger"')
  })

  it('keeps issuer facts and values visible but leaves the prose in the report', () => {
    const render = (entry: OpportunityItem) => renderToStaticMarkup(createElement(MemoryRouter, {
      initialEntries: ['/opportunities/us'],
    }, createElement(OpportunityList, { items: [entry], selected: null })))
    const html = render({
      ...item, expected_return: '0', expected_profit_per_share: '0',
      probability_of_gain: '0', probability_kind: 'subjective', probability_basis: '価格は横ばいと仮定。',
      scenarios: [{ label: '横ばい', terminal_value: '100', distributions: '0', probability: '1', profit_per_share: '0', return_fraction: '0', price_return_fraction: '0' }],
    })
    expect(html).toContain('基準価格 100.00 USD</span>')
    expect(html).toContain('評価日 <time dateTime="2026-12-09">2026-12-09</time>')
    expect(html).not.toMatch(/期間末|2027-12-09/)
    expect(html).toContain('割安の判断は保留')
    expect(html).not.toContain('原典の留保')
    expect(html).toMatch(/割安度[\s\S]*>20\.0%</)
    expect(html).toContain('期待収益率（期間累計） 0.0%')
    expect(html).toContain('利益確率 0.0%（主観推定）')
    expect(html).not.toMatch(/価格収益率（配当抜き） 基本/)
    expect(html).toContain('href="/opportunities/us?assessment=assessment-synthetic"')
    const unknown = render({ ...item, expected_return: null, current_value_per_share: null, value_discount: null, value_upside: null })
    expect(unknown).toContain('価格収益率（配当抜き・期間累計） 基本：10.0%')
    expect(unknown).not.toContain('次の定期開示')
    expect(unknown).not.toContain('期待収益率')
    expect(unknown).toContain('未算出')
    const ordinary = item.scenarios[0]
    const downside = { ...ordinary, label: '減益継続', terminal_value: '87.4999999999', profit_per_share: '-12.5000000001', return_fraction: '-0.125000000001', price_return_fraction: '-0.125000000001' }
    const single = render({ ...item, expected_return: null, scenarios: [downside] })
    expect(single).toContain('<span aria-hidden="true">価格収益率（配当抜き） 減益継続：-12.5%</span>')
    expect(single).toContain('価格収益率（配当抜き・期間累計） 減益継続：-12.5%')
    expect(single).not.toMatch(/期待収益率|共通軸/)
    const unweighted = render({ ...item, expected_return: null, scenarios: [
      { ...ordinary, label: '需要回復', terminal_value: '140', profit_per_share: '40', return_fraction: '0.4', price_return_fraction: '0.4' }, ordinary,
      downside,
    ] })
    expect(unweighted).toContain('<span class="sr-only">条件別価格収益率（配当抜き・累計の最小・最大） 減益継続：-12.5% ／ 需要回復：40.0%</span>')
    expect(unweighted).toContain('<span aria-hidden="true" class="grid')
    expect(unweighted).not.toMatch(/基本：|期待収益率|勝率|利益となる確率/)
    const tied = render({ ...item, expected_return: null, scenarios: [ordinary, { ...ordinary, label: '別の仮定', terminal_value: '108', distributions: '2', price_return_fraction: '0.08' }] })
    // Equal former total returns no longer hide a difference in the price outcome.
    expect(tied).toContain('別の仮定：8.0% ／ 基本：10.0%')
    const priceTied = render({ ...item, expected_return: null, scenarios: [ordinary,
      { ...ordinary, label: '分配あり', terminal_value: '110.0', distributions: '2', profit_per_share: '12', return_fraction: '0.12' }] })
    expect(priceTied.replace(/<!--.*?-->/g, '')).toContain('全2条件で同じ価格収益率（配当抜き） 10.0%')
    const noCases = render({ ...item, scenarios: [] })
    expect(noCases).not.toMatch(/1株価格損益|期待収益率/)
    expect(noCases).not.toContain('次の定期開示')
  })

  it('shows only the report count in the heading and keeps the input order on the same day', () => {
    const render = (items: OpportunityItem[]) => renderToStaticMarkup(createElement(MemoryRouter, null,
      createElement(OpportunityList, { items, selected: null })))
    const fixed = (terminal: string, profit: string, rate: string, gain: string) => ({
      ...item, expected_return: rate, expected_profit_per_share: profit, probability_of_gain: gain,
      probability_kind: 'subjective' as const, probability_basis: '単一ケースの比較例。',
      scenarios: [{ ...item.scenarios[0], terminal_value: terminal, profit_per_share: profit, return_fraction: rate, price_return_fraction: rate, probability: '1' }],
    })
    const rows = [
      { ...fixed('100', '0', '0', '0'), assessment_id: 'flat', ticker: 'AAA', share_class: 'A' },
      { ...fixed('110', '10', '0.1', '1'), assessment_id: 'gain', ticker: 'AAA', share_class: 'B' },
      { ...item, assessment_id: 'unweighted', ticker: 'BBB', expected_return: null },
      { ...fixed('70', '-30', '-0.3', '0'), assessment_id: 'loss', ticker: 'CCC' },
    ]
    const html = render(rows)
    expect(html).toMatch(/role="heading"[^>]*>公開レポート · 4件</)
    expect([...html.matchAll(/id="candidate-([^"]+)"/g)].map(match => match[1])).toEqual(['flat', 'gain', 'unweighted', 'loss'])
    expect(render(rows.slice(0, 1))).toMatch(/role="heading"[^>]*>公開レポート · 1件</)
  })

  it('shows different downside exposures even when two assessments have the same weighted return', () => {
    const scenario = (label: string, profit: number) => ({
      label, terminal_value: String(100 + profit), distributions: '0', probability: '0.5',
      profit_per_share: String(profit), return_fraction: String(profit / 100), price_return_fraction: String(profit / 100),
    })
    const render = (up: number, down: number, probabilityOfGain: string) => renderToStaticMarkup(createElement(MemoryRouter, null,
      createElement(OpportunityList, { selected: null, items: [{
        ...item, quote_price: '100', expected_profit_per_share: '10', expected_return: '0.1',
        probability_kind: 'subjective', probability_basis: '回復と低迷を同じ重みで比較する。',
        probability_of_gain: probabilityOfGain,
        scenarios: [scenario('回復', up), scenario('低迷', down)],
      }] })))
    const narrow = render(25, -5, '0.5')
    const wide = render(60, -40, '0.5')
    for (const html of [narrow, wide]) expect(html).toContain('期待収益率（期間累計） 10.0%')
    expect(narrow).toContain('<span class="sr-only">条件別価格収益率（配当抜き・累計の最小・最大） 低迷：-5.0% ／ 回復：25.0%</span>')
    expect(wide).toContain('<span class="sr-only">条件別価格収益率（配当抜き・累計の最小・最大） 低迷：-40.0% ／ 回復：60.0%</span>')
    expect(render(10, 10, '1')).not.toContain('条件別価格収益率')
  })

  it('compares scenario losses across differently priced shares without confusing the yen or dollar amount with its rate', () => {
    const assessment = (id: string, quote: number, value: string, loss: number) => ({
      ...item, assessment_id: id, ticker: id, quote_price: String(quote), comparison_quote_price: String(quote), current_value_per_share: value,
      probability_kind: null, probability_basis: null, probability_of_gain: null,
      expected_profit_per_share: null, expected_return: null,
      scenarios: [{ label: '減益', terminal_value: String(quote - loss), distributions: '0', probability: null,
        profit_per_share: String(-loss), return_fraction: String(-loss / quote), price_return_fraction: String(-loss / quote) }],
    })
    const { items } = parseOpportunityView({ ...frame, items: [
      assessment('A', 50, '62.5', 10), assessment('B', 200, '250', 20),
    ] }, 'us')
    const html = renderToStaticMarkup(createElement(MemoryRouter, null, createElement(OpportunityList, { items, selected: null })))
    expect(html).toContain('減益：-20.0%')
    expect(html).toContain('減益：-10.0%')
    expect(html).not.toMatch(/期待収益率|勝率/)
  })

  it.each([['jp', 'JPY'], ['us', 'USD']] as const)('orders %s reports by evaluation date, not quoted price date or republication', (market, currency) => {
    const older = {
      ...item, market: market.toUpperCase(), currency, quote_date: '2026-12-06', as_of: '2026-12-07',
      current_value_per_share: '400', value_discount: '0.75', value_upside: '3',
    }
    const newer = {
      ...older, assessment_id: 'another', ticker: 'YYYY', quote_date: '2026-12-04', as_of: '2026-12-10',
      current_value_per_share: '125', value_discount: '0.2', value_upside: '0.25',
    }
    const tied = {
      ...newer, assessment_id: 'same-date', ticker: 'AAAA', quote_date: '2026-12-08',
      current_value_per_share: '200', value_discount: '0.5', value_upside: '1',
    }
    const publication = { ...frame, market: older.market, published_at: '2026-12-12T17:05:00Z', items: [older, newer, tied] }
    const view = parseOpportunityView(publication, market)
    const renderList = (items: OpportunityItem[]) => renderToStaticMarkup(createElement(MemoryRouter, {
      initialEntries: [`/opportunities/${market}?assessment=${older.assessment_id}`],
    }, createElement(OpportunityList, { items, selected: older.assessment_id })))
    const list = renderList(view.items)
    const listedIds = (html: string) => [...html.matchAll(/id="candidate-([^"]+)"/g)].map(match => match[1])
    expect(listedIds(list)).toEqual([newer.assessment_id, tied.assessment_id, older.assessment_id])
    expect(renderList(parseOpportunityView({ ...publication, published_at: '2026-12-13T19:00:00Z' }, market).items)).toBe(list)
    expect(view.items.map(entry => entry.assessment_id)).toEqual([older.assessment_id, newer.assessment_id, tied.assessment_id])
    const [newerCard, tiedCard, olderCard] = list.split('</li>')
    for (const [card, entry] of [[newerCard, newer], [tiedCard, tied], [olderCard, older]] as const) {
      expect(card).toContain(`基準価格 100.00 ${currency}</span>`)
      expect(card).toContain(`評価日 <time dateTime="${entry.as_of}">${entry.as_of}</time>`)
      expect(card).toContain(`href="/opportunities/${market}?assessment=${entry.assessment_id}"`)
      expect(card).not.toContain(entry.horizon_end)
      expect(card).not.toMatch(/期間末|価格日|一覧公開|2026-12-04|2026-12-06|2026-12-08|2026-12-12/)
    }
    expect(newerCard.match(/dateTime="2026-12-10"/g)).toHaveLength(1)
    expect(newerCard).not.toContain('aria-current="page"')
    expect(olderCard).toContain('aria-current="page"')
    const report = renderToStaticMarkup(createElement(OpportunityDetail, { item: view.items[0] }))
    expect(report).toContain('評価日 <time dateTime="2026-12-07">2026-12-07</time>')
    expect(report).toContain('期間末 <time dateTime="2027-12-09">2027-12-09</time>')
    expect(report).toContain(`基準価格（1株）</dt><dd>100.00 ${currency}</dd>`)
    expect(report).toContain('推定1株価値（配当抜き）</dt>')
    expect(report).not.toMatch(/価格日|2026-12-06|2026-12-10|2026-12-12/)
    expect(view.items[0]?.quote_date).toBe('2026-12-06')
    const sameDay = renderToStaticMarkup(createElement(OpportunityDetail, { item: view.items[1] }))
    expect(sameDay).toContain(`基準価格（1株）</dt><dd>100.00 ${currency}</dd>`)
    expect(sameDay).toContain('評価日 <time dateTime="2026-12-10">2026-12-10</time>')
    expect(sameDay.match(/dateTime="2026-12-10"/g)).toHaveLength(1)
    expect(sameDay).not.toContain('価格日')
  })

  it('preserves a partial assessment without turning an omitted perspective into neutral', () => {
    const parse = (entry: unknown) => parseOpportunityView({ ...frame, items: [entry] }, 'us').items[0]
    const rows = [
      { model_id: 'company_growth', strength: 0, confidence: 'high', summary: '利益の伸びと希薄化が相殺する。' },
      { model_id: 'market_context', strength: -2, confidence: 'low', summary: '金利上昇が評価を抑える。' },
    ]
    expect(parse(item).model_assessments).toBeUndefined()
    expect(parse({ ...item, model_assessments: [] }).model_assessments).toEqual([])
    expect(parse({ ...item, model_assessments: rows }).model_assessments).toEqual(rows)
  })

  it('rejects ambiguous model assessments rather than inventing a direction or confidence', () => {
    const row = { model_id: 'company_financials', strength: 1, confidence: 'medium', summary: '現金創出力が支える。' }
    for (const invalid of [
      null, {}, [row, row], [{ ...row, model_id: 'other' }], [{ ...row, strength: '1' }],
      [{ ...row, strength: 3 }], [{ ...row, confidence: '80%' }], [{ ...row, summary: '  ' }],
    ]) {
      expect(() => parseOpportunityView({ ...frame, items: [{ ...item, model_assessments: invalid }] }, 'us'))
        .toThrow('Invalid opportunity view')
    }
  })

  it('keeps empty, unpublished, unreadable, and unauthorized distinct', () => {
    expect(parseOpportunityView({ ...frame, status: 'empty', items: [] }, 'us').status).toBe('empty')
    expect(() => parseOpportunityView({ ...frame, items: [] }, 'us')).toThrow('Invalid opportunity view')
    expect(opportunityReadFailure(new ApiError(404, 'Not Found'))).toBe('error')
    expect(opportunityReadFailure(new ApiError(401, 'unauthorized'))).toBe('unauthorized')
    expect(opportunityReadFailure(new ApiError(403, 'denied'))).toBe('error')
    expect(opportunityReadFailure(new TypeError('malformed'))).toBe('error')
    expect(opportunityReadFailure(new ApiError(500, 'unreadable'))).toBe('error')
  })

  it('never changes market, currency, or quote date silently', () => {
    expect(() => parseOpportunityView(frame, 'jp')).toThrow()
    expect(() => parseOpportunityView({ ...frame, items: [{ ...item, currency: 'JPY' }] }, 'us')).toThrow()
    expect(() => parseOpportunityView({ ...frame, items: [{ ...item, quote_date: '2026-12-10' }] }, 'us')).toThrow()
    for (const quote_date of [undefined, null, '2026-12-00']) {
      expect(() => parseOpportunityView({ ...frame, items: [{ ...item, quote_date }] }, 'us')).toThrow('Invalid opportunity view')
    }
    expect(() => parseOpportunityView({ ...frame, items: [{ ...item, as_of: undefined }] }, 'us')).toThrow()
    expect(() => parseOpportunityView({ ...frame, items: [item, item] }, 'us')).toThrow()
  })

  it('keeps JPX public routes and date-matched daily PDF links, not arbitrary host paths', () => {
    const links = [
      'https://www.jpx.co.jp/markets/equities/suspended/view.html',
      'https://www2.jpx.co.jp/disc/issuer.pdf',
      'https://www.jpx.co.jp/automation/markets/statistics-equities/daily/files/202610/stq_20261022.pdf',
    ]
    for (const link of links) expect(publicOpportunityEvidence(link)).toBe(link)
  })

  it.each([
    'http://www.sec.gov/Archives/edgar/data/1234/report.htm',
    'https://www.sec.gov.evil.test/Archives/edgar/data/1234/report.htm',
    'https://www.sec.gov@private.test/Archives/edgar/data/1234/report.htm',
    'https://localhost/private',
    'https://www.sec.gov/Archives/edgar/data/1234/report.htm?token=fake',
    'https://www.sec.gov/private/report',
    'https://www.jpx.co.jp/private/report.html',
    'https://www2.jpx.co.jp/private/issuer.pdf',
    'https://www.jpx.co.jp/automation/markets/statistics-equities/daily/files/202609/stq_20261022.pdf',
    'https://www.jpx.co.jp/automation/markets/statistics-equities/daily/files/202610/report.pdf',
    'https://www.boj.or.jp/statistics/price.pdf?',
    'https://www.boj.or.jp/statistics/price.pdf#',
    'https://www.boj.or.jp/statistics/a%2f%2e%2e/private.pdf',
    'https://www.boj.or.jp/statistics/%5c..%5cprivate.pdf',
    'https://www.boj.or.jp/statistics/invalid%zz.pdf',
    'https://www.boj.or.jp/statistics/invalid%FF.pdf',
    'https://%77ww.boj.or.jp/statistics/price.pdf',
    'https://www.mof.go.jp/tax_policy_private/report.html',
    'https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100Z7NE.pdf?page=2',
    'https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100Z7NE.pdf#page=2',
    'https://disclosure2dl.edinet-fsa.go.jp/other/pdf/S100Z7NE.pdf',
    'https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/not-a-filing.pdf',
    'data:,not-a-link',
  ])('does not create a link for an unproved public address (%s)', source => {
    expect(publicOpportunityEvidence(source)).toBeUndefined()
  })
})
