import { fetchJson, type PageViewPath } from './client'

// A mounted page owns these independent reads. On unmount, neither late data
// nor a late error may replace the next page's result.
export function pageReads() {
  const controller = new AbortController()
  const { signal } = controller

  function read<T>(path: PageViewPath, apply: (value: T) => void, fail: (reason: unknown) => void) {
    void fetchJson<T>(path, { signal })
      .then(value => { if (!signal.aborted) apply(value) })
      .catch((reason: unknown) => { if (!signal.aborted) fail(reason) })
  }

  return { read, cancel: () => controller.abort() }
}
