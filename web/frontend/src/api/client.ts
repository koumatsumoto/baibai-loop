import routeContract from '../../../contracts/routes.json'
import { clearViewPassword, getViewPassword, notifyAuthRequired } from './auth'

export type PageViewPath = keyof typeof routeContract.routes

export class ApiError extends Error {
  readonly status: number

  constructor(status: number, statusText: string) {
    super(`API request failed: ${status} ${statusText}`)
    this.name = 'ApiError'
    this.status = status
  }
}

// Only the Worker’s missing-object response means the current view is unpublished.
export class UnpublishedViewError extends ApiError {}

export async function fetchJson<T>(path: PageViewPath, { signal }: Pick<RequestInit, 'signal'> = {}): Promise<T> {
  if (!Object.hasOwn(routeContract.routes, path)) throw new TypeError('Unknown page view')
  const headers = new Headers({ Accept: 'application/json' })
  const password = getViewPassword()
  const clearRejectedCredential = () => {
    if (getViewPassword() === password) clearViewPassword()
  }

  if (password) {
    try {
      headers.set('Authorization', `Bearer ${password}`)
    } catch {
      // Invalid stored values fail before fetch; let the form recover.
      clearRejectedCredential()
      notifyAuthRequired('rejected')
      throw new ApiError(401, 'Stored view password is not a valid header value')
    }
  }

  const response = await fetch(path, { signal, headers })
  if (!response.ok) {
    if (response.status === 401 && !signal?.aborted && password === getViewPassword()) {
      clearRejectedCredential()
      notifyAuthRequired(password !== null ? 'rejected' : 'required')
    }
    if (response.status === 404) {
      const missingView = await response.json().then(body => body?.detail === 'view not found', () => false)
      if (missingView) throw new UnpublishedViewError(response.status, response.statusText)
    }
    throw new ApiError(response.status, response.statusText)
  }
  return (await response.json()) as T
}
