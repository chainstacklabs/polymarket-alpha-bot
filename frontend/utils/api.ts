/** Helpers for reading backend responses defensively. */

export type Json = Record<string, unknown>

/** Parsed JSON object, or null for an empty / non-JSON / non-object body. */
export async function readJson(res: Response): Promise<Json | null> {
  try {
    const data = await res.json()
    return data && typeof data === 'object' ? (data as Json) : null
  } catch {
    return null
  }
}

/** FastAPI `detail` is a string, or a list of validation errors. */
export function errorDetail(data: unknown, fallback: string): string {
  if (!data || typeof data !== 'object') return fallback
  const d = data as Json
  if (typeof d.detail === 'string' && d.detail) return d.detail
  if (Array.isArray(d.detail)) {
    const msgs = d.detail
      .map((x) => (x && typeof x === 'object' ? (x as Json).msg : x))
      .filter((m): m is string => typeof m === 'string')
    if (msgs.length) return msgs.join('; ')
  }
  if (typeof d.error === 'string' && d.error) return d.error
  return fallback
}

/** A sell the exchange accepted but hasn't matched yet ("delayed"). */
export function isPendingLeg(leg: unknown): boolean {
  if (!leg || typeof leg !== 'object') return false
  const l = leg as Json
  return l.pending === true || l.order_status === 'delayed'
}

export const SELL_PENDING_MESSAGE =
  'Sell pending on Polymarket — check Positions'
