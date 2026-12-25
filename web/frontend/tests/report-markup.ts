import { createElement } from 'react'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { renderToStaticMarkup } from 'react-dom/server'

// Remove only the presentational number wrappers so the report's existing
// assertions still compare the exact value, neighboring labels and markup.
export function renderReportMarkup(...args: Parameters<typeof renderToStaticMarkup>) {
  return renderToStaticMarkup(createElement(TooltipProvider, null, args[0]), args[1]).replace(
    /<span class="([^"]*\btype-numeric\b[^"]*)">([^<]*)(?:<span class="numeric-fraction">(\d+)<\/span>([^<]*))?<\/span>/g,
    (_, classes: string, prefix: string, fraction = '', suffix = '') => {
      const otherClasses = classes.split(' ').filter(name => name !== 'type-numeric').join(' ')
      const text = prefix + fraction + suffix
      return otherClasses ? `<span class="${otherClasses}">${text}</span>` : text
    },
  )
}
