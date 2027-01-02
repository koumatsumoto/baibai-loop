export function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

export function text(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0
}

export function decimal(value: unknown): value is string {
  return typeof value === 'string' && /^-?\d+(?:\.\d+)?$/.test(value) && Number.isFinite(Number(value))
}

export function digest(value: unknown): boolean {
  return typeof value === 'string' && /^[0-9a-f]{64}$/.test(value)
}

export function oneOf(value: unknown, allowed: readonly string[]): boolean {
  return typeof value === 'string' && allowed.includes(value)
}

export function nullable(value: unknown, predicate: (x: unknown) => boolean): boolean {
  return value === null || predicate(value)
}

export function counts(value: unknown, keys: readonly string[]): boolean {
  return record(value) && keys.every(key => typeof value[key] === 'number' && Number.isSafeInteger(value[key]) && value[key] >= 0)
}

