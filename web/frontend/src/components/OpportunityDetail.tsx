import { OPPORTUNITY_CONCLUSIONS, OPPORTUNITY_DISCOUNT_EXPLANATION, OPPORTUNITY_INVESTOR_COST_BASIS, OPPORTUNITY_QUOTE_BASIS, OPPORTUNITY_RETURN_BASIS, PROBABILITY_KINDS, opportunityComparison, publicOpportunityEvidence } from '../api/opportunities'
import type { OpportunityItem, OpportunityScenario } from '../api/types'
import { formatComparisonFraction, formatEstimatedAmount, formatModeledProfit, formatPriceProfit, formatLocalAmount, formatProbability } from '../lib/format'
import { tradingViewStockLink } from '../lib/trading-view'
import { InfoHint } from './InfoHint'
import { NumericText } from './NumericText'
import { OpportunityBar } from './OpportunityBar'
import { OpportunityModelChart } from './OpportunityModelChart'
import { SectionCard } from './SectionCard'
import { SectorIcon } from './SectorIcon'
import { TradingViewButton } from './TradingViewButton'
import { CardDisclosureSummary } from './ui/card'

const EVIDENCE_LINK_CLASS = 'type-body underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring'

function priceScenarioGroups(scenarios: OpportunityScenario[]): OpportunityScenario[][] {
  // Only share a bar for exactly the same price-only result. Preserve all distinct
  // condition labels; different economic assumptions can produce the same price.
  const key = (scenario: OpportunityScenario) => JSON.stringify([scenario.terminal_value, scenario.price_return_fraction])
  const byResult = new Map<string, OpportunityScenario[]>()
  for (const scenario of scenarios) {
    const group = byResult.get(key(scenario)) ?? []
    group.push(scenario)
    byResult.set(key(scenario), group)
  }
  return scenarios.flatMap(scenario => {
    const group = byResult.get(key(scenario))!
    const distinctLabels = new Set(group.map(entry => entry.label.trim())).size === group.length
    const distinctDistributions = new Set(group.map(entry => Number(entry.distributions))).size === group.length
    if (group.length === 1 || !distinctLabels || !distinctDistributions) return [[scenario]]
    return group[0] === scenario ? [group] : []
  })
}

function ScenarioComparison({ item }: { item: OpportunityItem }) {
  const { scenarios, currency } = item
  const unweighted = scenarios.every(s => s.probability == null)
  const groups = unweighted ? priceScenarioGroups(scenarios) : scenarios.map(scenario => [scenario])
  const hasDistributions = scenarios.some(s => Number(s.distributions) > 0)
  const returnLabel = '累計価格収益率（配当抜き・費用前）'
  // Equal moves on either side of zero should occupy equal lengths, including for one-sided cases.
  const scale = Math.max(...scenarios.map(s => Math.abs(Number(s.price_return_fraction)))) || 1
  return (
    <figure className="min-w-0 space-y-2">
      <figcaption className="flex items-center justify-between gap-2">
        <div className="min-w-0">
          <h3 className="type-heading">{unweighted ? '条件別の1株価格損益（確率未設定）' : 'シナリオ別の1株価格損益'}</h3>
          <p className="type-meta text-muted-foreground">{returnLabel}</p>
        </div>
        <InfoHint label="1株価格損益">基準価格から期間末価値までの値動き。{returnLabel}：{OPPORTUNITY_RETURN_BASIS}。目盛りは銘柄別で中央<NumericText text="0.0%" />です。{hasDistributions && ' 分配を含む損益は下の試算の内訳に示します。'}{groups.some(group => group.length > 1) && ' 価格損益が同じで分配額が異なる条件は棒を1本にまとめます。条件が同じとは限りません。'}</InfoHint>
      </figcaption>
      <ul className="grid gap-2 type-body">
        {groups.map((group, index) => {
          const [s] = group
          return (
            <li className="grid min-w-0 gap-1" key={`${index}:${s.label}`}>
              <div className="flex flex-wrap items-baseline gap-x-3">
                <span className="flex flex-wrap items-baseline gap-x-2">
                  {group.length > 1
                    ? <span role="list" aria-label="同じ価格試算の条件" className="grid min-w-0 gap-0.5">{group.map(scenario => <span role="listitem" key={scenario.label}>{scenario.label}</span>)}</span>
                    : <span>{s.label}</span>}
                  {s.probability != null && <span className="type-meta whitespace-nowrap text-muted-foreground">発生確率 <NumericText text={formatProbability(s.probability)} /></span>}
                </span>
                <span className="ms-auto font-semibold"><NumericText text={formatPriceProfit(s.terminal_value, item.quote_price, currency)} />（<NumericText text={formatComparisonFraction(s.price_return_fraction)} />）</span>
              </div>
              <OpportunityBar fraction={Number(s.price_return_fraction) / scale} kind="return" />
            </li>
          )
        })}
      </ul>
    </figure>
  )
}

function ReportIntroduction({ item, hasEvidenceLinks }: { item: OpportunityItem; hasEvidenceLinks: boolean }) {
  const { report_context: context } = item
  return (
    <>
      {context && (
        <section className="grid gap-2 whitespace-pre-line">
          <div className="flex flex-wrap items-baseline justify-between gap-x-3">
            <h3 className="type-heading">企業概要</h3>
            {hasEvidenceLinks && <a className={EVIDENCE_LINK_CLASS} href="#sources">出典へ</a>}
          </div>
          <ReportProse body={context.company_overview} />
          {context.company_background && (
            <div className="grid gap-1">
              <h4 className="type-meta font-semibold text-muted-foreground">沿革・理念</h4>
              <ReportProse body={context.company_background} />
            </div>
          )}
        </section>
      )}
      {item.gi_effect && <section className="grid gap-2 whitespace-pre-line"><h3 className="type-heading">マクロ・業界</h3><ReportProse body={item.gi_effect} /></section>}
      {context && <section className="grid gap-2 whitespace-pre-line"><h3 className="type-heading">財務と成長</h3><ReportProse body={context.finance_and_growth} /></section>}
    </>
  )
}

function ReportRationale({ item, hasEvidenceLinks }: { item: OpportunityItem; hasEvidenceLinks: boolean }) {
  return (
    <section className="grid gap-2 whitespace-pre-line">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3">
        <h3 className="type-heading">{item.report_context ? '評価の根拠' : '企業と評価'}</h3>
        {!item.report_context && hasEvidenceLinks && <a className={EVIDENCE_LINK_CLASS} href="#sources">出典へ</a>}
        {item.countercase.trim() !== '' && <a className={EVIDENCE_LINK_CLASS} href="#countercase">反証へ</a>}
      </div>
      <ReportProse body={item.rationale} />
    </section>
  )
}

function ReportProse({ body }: { body: string }) {
  // A blank line is a paragraph the author already chose. A single newline stays in its paragraph.
  return body.split(/\r?\n(?:[^\S\r\n]*\r?\n)+/).map((paragraph, index) => (
    <p className={index === 0 ? 'report-prose' : 'report-prose mt-2'} key={index}>{paragraph}</p>
  ))
}

export function OpportunityDetail({ item, shareClass = item.share_class }: { item: OpportunityItem; shareClass?: string }) {
  const { currency, comparison_quote_price: comparisonPrice } = item
  const { adjustedPrice, discountLabel } = opportunityComparison(item)
  const includesDistributions = item.scenarios.some(s => Number(s.distributions) > 0)
  const code = `${item.ticker} · ${shareClass}`
  const link = tradingViewStockLink(item)
  const evidence = item.evidence.map(({ label, public_url }) => ({ label, url: publicOpportunityEvidence(public_url) }))
  const linkedEvidence = evidence.filter(source => source.url !== undefined)
  const otherEvidence = evidence.filter(source => source.url === undefined)
  const hasEvidenceLinks = linkedEvidence.length > 0
  return (
    <SectionCard
      title={item.company_name ? `${item.company_name} · ${code}` : code}
      description={<span className="type-meta">評価日 <time dateTime={item.as_of}>{item.as_of}</time></span>}
      leading={<SectorIcon ticker={item.ticker} sector={item.sector} />}
      action={link && <TradingViewButton ticker={item.ticker} link={link} />}
      padded
    >
      <div className="grid min-w-0 gap-5 type-body [overflow-wrap:anywhere]">
        <ReportIntroduction item={item} hasEvidenceLinks={hasEvidenceLinks} />
        <section className="grid gap-3">
          <div className="flex items-center justify-between gap-2">
            <div className="grid min-w-0 gap-1">
              <h3 className="type-heading">評価の概要</h3>
              <p className="border-l-2 border-primary-action pl-3 type-heading text-lg">{OPPORTUNITY_CONCLUSIONS[item.conclusion]}</p>
              <span className="type-meta text-muted-foreground">期間末 <time dateTime={item.horizon_end}>{item.horizon_end}</time></span>
            </div>
            <InfoHint label="割安評価">
              <p>{OPPORTUNITY_QUOTE_BASIS}</p>
              {item.quote_date !== item.as_of && <p className="mt-2">基準価格の日付：<time dateTime={item.quote_date}>{item.quote_date}</time></p>}
              {comparisonPrice != null
                ? <p className="mt-2">{OPPORTUNITY_DISCOUNT_EXPLANATION} 推定価値との差は比較価格に対する比率です。</p>
                : item.current_value_per_share != null && <p className="mt-2">推定価値は当時の評価の記載額です。分配の比較条件は未確認です。</p>}
              {(item.expected_profit_per_share != null || item.expected_return != null) && <p className="mt-2">期待損益・期待収益率：{OPPORTUNITY_RETURN_BASIS}。</p>}
            </InfoHint>
          </div>
          <dl className="grid grid-cols-2 gap-3 rounded-lg bg-surface-subtle p-3 [&_dt]:type-meta [&_dd]:font-semibold">
            <div>
              <dt>基準価格（1株）</dt>
              <dd>
                <NumericText text={formatLocalAmount(item.quote_price, currency)} />
                {adjustedPrice != null && (
                  <span className="block type-meta font-normal text-muted-foreground">配当控除後価格 <NumericText text={formatEstimatedAmount(adjustedPrice, currency)} /></span>
                )}
              </dd>
            </div>
            {(comparisonPrice != null || item.current_value_per_share != null) && (
              <div>
                <dt>{comparisonPrice == null ? '推定1株価値' : '推定1株価値（配当抜き）'}</dt>
                <dd>{item.current_value_per_share == null
                  ? <span className="type-meta font-normal text-muted-foreground">未算出</span>
                  : <NumericText text={formatEstimatedAmount(item.current_value_per_share, currency)} />}</dd>
              </div>
            )}
            {comparisonPrice == null ? (
              <div><dt>割安度</dt><dd className="type-meta font-normal text-muted-foreground">比較未確認</dd></div>
            ) : (
              <>
                {item.value_discount != null && <div><dt>{discountLabel}（価値比）</dt><dd><NumericText text={formatComparisonFraction(item.value_discount)} /></dd></div>}
                {item.value_upside != null && <div><dt>推定価値との差（比較価格比）</dt><dd><NumericText text={formatComparisonFraction(item.value_upside)} /></dd></div>}
              </>
            )}
            {item.expected_profit_per_share != null && <div><dt>期待損益（1株{includesDistributions && '・分配込み'}）</dt><dd><NumericText text={formatModeledProfit(item.expected_profit_per_share, currency)} /></dd></div>}
            {item.expected_return != null && <div><dt>期待収益率（期間累計{includesDistributions && '・分配込み'}）</dt><dd><NumericText text={formatComparisonFraction(item.expected_return)} /></dd></div>}
            {item.probability_of_gain != null && (
              <div>
                <dt>利益となる確率（{includesDistributions && '分配込み、'}{OPPORTUNITY_INVESTOR_COST_BASIS}{item.probability_kind && `、${PROBABILITY_KINDS[item.probability_kind]}`}）</dt>
                <dd><NumericText text={formatProbability(item.probability_of_gain)} /></dd>
              </div>
            )}
          </dl>
        </section>
        {item.scenarios.length > 0 && <ScenarioComparison item={item} />}
        {item.scenarios.length > 0 && (
          <details className="type-body">
            <CardDisclosureSummary>試算の内訳（1株{includesDistributions && '・分配込み'}）{item.probability_basis && '・確率の根拠'}</CardDisclosureSummary>
            {item.scenarios.map((s, index) => (
              <div className="mt-2" key={`${index}:${s.label}`}>
                <h4 className="font-medium">{s.label}</h4>
                <p>期間末価値 <NumericText text={formatLocalAmount(s.terminal_value, currency)} /> · 分配 <NumericText text={formatLocalAmount(s.distributions, currency)} /></p>
                {Number(s.distributions) > 0 && <p>分配込みの損益 <NumericText text={formatModeledProfit(s.profit_per_share, currency)} />（<NumericText text={formatComparisonFraction(s.return_fraction)} />）</p>}
              </div>
            ))}
            {item.probability_basis && <p className="report-prose mt-2 whitespace-pre-line">確率の根拠：{item.probability_basis}</p>}
          </details>
        )}
        <OpportunityModelChart assessments={item.model_assessments} />
        {!item.report_context && <ReportRationale item={item} hasEvidenceLinks={hasEvidenceLinks} />}
        <section className="grid gap-2 whitespace-pre-line"><h3 className="type-heading">見直す条件</h3><ReportProse body={item.revisit_when} /></section>
        {item.report_context && <ReportRationale item={item} hasEvidenceLinks={hasEvidenceLinks} />}
        <section className="grid gap-2 whitespace-pre-line"><h3 className="scroll-mt-3 type-heading md:scroll-mt-16" id="countercase" tabIndex={-1}>最大の反証</h3><ReportProse body={item.countercase} /></section>
        {evidence.length > 0 && (
          <section className="grid gap-2">
            <h3 className="scroll-mt-3 type-heading md:scroll-mt-16" id="sources" tabIndex={-1}>出典</h3>
            {hasEvidenceLinks && (
              <ul className="grid gap-1">
                {linkedEvidence.map(({ label, url }, index) => (
                  <li key={`${index}:${label}`}>
                    <a className={EVIDENCE_LINK_CLASS} href={url} rel="noreferrer noopener" target="_blank">{label}</a>
                  </li>
                ))}
              </ul>
            )}
            {otherEvidence.length > 0 && (
              <details className="type-body">
                <CardDisclosureSummary>{hasEvidenceLinks ? 'その他の参照資料' : '参照資料'}</CardDisclosureSummary>
                <ul className="grid gap-1 text-muted-foreground">
                  {otherEvidence.map(({ label }, index) => <li key={`${index}:${label}`}>{label}</li>)}
                </ul>
              </details>
            )}
          </section>
        )}
      </div>
    </SectionCard>
  )
}
