import { clearViewPassword, getViewPassword, notifyAuthRequired } from './auth'

const API_PREFIX = '/api/'

export class ApiError extends Error {
  readonly status: number

  constructor(status: number, statusText: string) {
    super(`API request failed: ${status} ${statusText}`)
    this.name = 'ApiError'
    this.status = status
  }
}

export async function fetchJson<T>(path: string, init?: RequestInit): Promise<T> {
  // Compose the caller's headers with the JSON Accept header; only Accept is forced.
  const headers = new Headers(init?.headers)
  headers.set('Accept', 'application/json')

  const isApiRequest = path.startsWith(API_PREFIX)
  const password = isApiRequest ? getViewPassword() : null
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

  const response = await fetch(path, { ...init, headers })
  if (!response.ok) {
    if (response.status === 401 && isApiRequest && password === getViewPassword()) {
      clearRejectedCredential()
      notifyAuthRequired(password !== null ? 'rejected' : 'required')
    }
    throw new ApiError(response.status, response.statusText)
  }
  return (await response.json()) as T
}
