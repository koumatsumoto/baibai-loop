import { OPPORTUNITY_CONCLUSIONS, publicOpportunityEvidence } from '../api/opportunities'
import type { OpportunityItem } from '../api/types'
import { formatFraction, formatLocalAmount } from '../lib/format'
import { OpportunityModelChart } from './OpportunityModelChart'
import { SectionCard } from './SectionCard'

// A direct link can arrive before the requested report has loaded and its fragment exists.
function openLinkedCountercase(heading: HTMLHeadingElement | null) {
  if (heading && window.location.hash === `#${heading.id}`) {
    heading.focus({ preventScroll: true })
    heading.scrollIntoView({ block: 'start' })
  }
}

export function OpportunityDetail({ item }: { item: OpportunityItem }) {
  const { currency } = item
  return (
    <SectionCard title={`${item.ticker} · ${item.share_class}`} padded>
      <div className="grid gap-5 break-words">
        <div className="border-l-2 border-primary-action pl-3">
          <h3 className="text-lg font-semibold">{OPPORTUNITY_CONCLUSIONS[item.conclusion]}</h3>
          <p className="mt-1 text-sm text-muted-foreground">評価基準日 <time dateTime={item.as_of}>{item.as_of}</time> · 評価期間末 <time dateTime={item.horizon_end}>{item.horizon_end}</time></p>
        </div>
        <section>
          <h3 className="font-medium">評価の根拠</h3>
          <p className="whitespace-pre-line">{item.rationale}</p>
          <a className="text-sm underline" href="#countercase">この評価への反証を読む</a>
        </section>
        <section className="grid gap-2">
          <h3 className="font-semibold">価格と評価価値</h3>
          <dl className="grid gap-x-4 gap-y-2 text-sm sm:grid-cols-2">
            <div><dt>比較価格（1株）</dt><dd>{formatLocalAmount(item.quote_price, currency)} · <time dateTime={item.quote_date}>{item.quote_date}</time></dd></div>
            {item.current_value_per_share != null && <div><dt>評価時点の1株価値</dt><dd>{formatLocalAmount(item.current_value_per_share, currency)}</dd></div>}
            {item.value_discount != null && <div><dt>割安度（評価価値に対して）</dt><dd>{formatFraction(item.value_discount)}</dd></div>}
            {item.value_upside != null && <div><dt>評価時点の1株価値までの差（比較価格に対して）</dt><dd>{formatFraction(item.value_upside)}</dd></div>}
          </dl>
        </section>
        <section className="grid gap-2">
          <h3 className="font-semibold">評価期間の見通し</h3>
          <dl className="grid gap-x-4 gap-y-2 text-sm sm:grid-cols-2">
            <div><dt>期待損益（1株）</dt><dd>{item.expected_profit_per_share == null ? '未算出' : formatLocalAmount(item.expected_profit_per_share, currency)}</dd></div>
            <div><dt>期待収益率（期間累計）</dt><dd>{item.expected_return == null ? '未算出' : formatFraction(item.expected_return)}</dd></div>
            {item.probability_of_gain != null && <div><dt>利益となる確率（評価上の推定）</dt><dd>{formatFraction(item.probability_of_gain)}</dd></div>}
          </dl>
          {item.probability_basis && (
            <p className="whitespace-pre-line text-sm">
              <strong>確率の根拠{item.probability_kind === 'subjective' ? '（主観推定）' : item.probability_kind === 'observed' ? '（観測）' : ''}：</strong>{item.probability_basis}
            </p>
          )}
        </section>
        <OpportunityModelChart assessments={item.model_assessments} />
        <div className="grid gap-4">
          <section><h3 className="scroll-mt-16 font-medium" id="countercase" ref={openLinkedCountercase} tabIndex={-1}>反証</h3><p className="whitespace-pre-line">{item.countercase}</p></section>
          <section><h3 className="font-medium">再評価する条件</h3><p className="whitespace-pre-line">{item.revisit_when}</p></section>
          {item.gi_effect && <section><h3 className="font-medium">市場・世界動向の影響</h3><p className="whitespace-pre-line">{item.gi_effect}</p></section>}
        </div>
        {item.scenarios.length > 0 && (
          <section className="grid gap-2">
            <h3 className="font-medium">シナリオ別の評価（1株）</h3>
            <ul className="grid gap-2">
              {item.scenarios.map((scenario, index) => (
                <li className="rounded-lg border p-3" key={`${index}:${scenario.label}`}>
                  <h4 className="font-medium">{scenario.label}</h4>
                  <dl className="mt-2 grid gap-2 text-sm sm:grid-cols-2">
                    <div><dt>期間末価値</dt><dd>{formatLocalAmount(scenario.terminal_value, currency)}</dd></div>
                    <div><dt>期間中の分配</dt><dd>{formatLocalAmount(scenario.distributions, currency)}</dd></div>
                    <div><dt>損益</dt><dd>{formatLocalAmount(scenario.profit_per_share, currency)}</dd></div>
                    <div><dt>比較価格からの収益率（期間累計）</dt><dd>{formatFraction(scenario.return_fraction)}</dd></div>
                    {scenario.probability != null && <div><dt>シナリオの確率</dt><dd>{formatFraction(scenario.probability)}</dd></div>}
                  </dl>
                </li>
              ))}
            </ul>
          </section>
        )}
        {item.evidence.length > 0 && (
          <section className="grid gap-2">
            <h3 className="font-medium">出典</h3>
            <ul className="grid gap-1">
              {item.evidence.map((source, index) => {
                const url = publicOpportunityEvidence(source.public_url)
                return (
                  <li key={`${index}:${source.label}`}>
                    {url ? <a className="underline" href={url} rel="noreferrer noopener" target="_blank">{source.label}</a> : source.label}
                  </li>
                )
              })}
            </ul>
          </section>
        )}
      </div>
    </SectionCard>
  )
}
