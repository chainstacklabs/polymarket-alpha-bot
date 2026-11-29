/**
 * Shared position helpers: status derived from live balances, and the
 * exit / redeem / remove calls with their result handling.
 */

import { getApiBaseUrl } from '@/config/api-config'
import type { Position } from '@/app/positions/page'

const DUST = 0.01

export type PositionSide = 'target' | 'cover'

export type ActionTone = 'success' | 'warning' | 'error'

export interface ActionOutcome {
  tone: ActionTone
  message: string
  details?: string[]
}

// =============================================================================
// STATUS (from balances, not CLOB bookkeeping)
// =============================================================================

export function sideBalances(p: Position, side: PositionSide) {
  return side === 'target'
    ? {
        wanted: p.target_balance,
        unwanted: p.target_unwanted_balance,
        orderId: p.target_clob_order_id,
        filled: p.target_clob_filled,
        selling: p.selling_target,
        resolved: !!p.target_resolved,
      }
    : {
        wanted: p.cover_balance,
        unwanted: p.cover_unwanted_balance,
        orderId: p.cover_clob_order_id,
        filled: p.cover_clob_filled,
        selling: p.selling_cover,
        resolved: !!p.cover_resolved,
      }
}

/** An order for the unwanted side is resting on the CLOB. */
function sideOrderOpen(p: Position, side: PositionSide): boolean {
  const s = sideBalances(p, side)
  return !!s.orderId && !s.filled
}

/** Unwanted tokens are still held and nothing is selling them. */
export function sideNeedsSell(p: Position, side: PositionSide): boolean {
  const s = sideBalances(p, side)
  // A resolved market can't be sold on; its tokens are redeemed instead.
  return (
    s.unwanted >= DUST && !s.resolved && !s.selling && !sideOrderOpen(p, side)
  )
}

export function positionNeedsSell(p: Position): boolean {
  return (
    p.state !== 'complete' &&
    (sideNeedsSell(p, 'target') || sideNeedsSell(p, 'cover'))
  )
}

/** The backend is selling one of the legs right now. */
export function positionSelling(p: Position): boolean {
  return !!p.selling_target || !!p.selling_cover
}

export function positionHasTokens(p: Position): boolean {
  return (
    p.state !== 'complete' &&
    (p.target_balance >= DUST ||
      p.target_unwanted_balance >= DUST ||
      p.cover_balance >= DUST ||
      p.cover_unwanted_balance >= DUST)
  )
}

export function getSideStatus(
  p: Position,
  side: PositionSide
): { label: string; color: string } {
  const s = sideBalances(p, side)
  if (s.selling) return { label: 'SELLING', color: 'text-amber' }
  if (s.resolved) return { label: 'RESOLVED', color: 'text-text-muted' }
  if (s.unwanted >= DUST) {
    if (sideOrderOpen(p, side)) return { label: 'PENDING', color: 'text-amber' }
    return { label: 'NEEDS SELL', color: 'text-rose' }
  }
  if (s.wanted >= DUST) return { label: 'HELD', color: 'text-emerald' }
  return { label: 'EMPTY', color: 'text-text-muted' }
}

export function getRowStatus(p: Position): {
  icon: string
  color: string
  border: string
  title: string
} {
  if (p.state === 'complete') {
    return {
      icon: '—',
      color: 'text-text-muted',
      border: '',
      title: 'Closed: no tokens left',
    }
  }
  if (positionSelling(p)) {
    return {
      icon: '⏳',
      color: 'text-amber',
      border: 'border-l-amber',
      title: 'Selling on Polymarket',
    }
  }
  if (positionNeedsSell(p)) {
    return {
      icon: '✗',
      color: 'text-rose',
      border: 'border-l-rose',
      title: 'Unwanted tokens still held: exit or sell them',
    }
  }
  if (p.state === 'pending') {
    return {
      icon: '⏳',
      color: 'text-amber',
      border: 'border-l-amber',
      title: 'Sell order for the unwanted side is open',
    }
  }
  if (p.state === 'partial') {
    return {
      icon: '⏳',
      color: 'text-amber',
      border: 'border-l-amber',
      title: 'Only one leg held: not hedged',
    }
  }
  return {
    icon: '✓',
    color: 'text-emerald',
    border: '',
    title: 'Active: both legs held',
  }
}

// =============================================================================
// HTTP HELPERS
// =============================================================================

type Json = Record<string, unknown>

async function readJson(res: Response): Promise<Json | null> {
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
      .map((x) =>
        x && typeof x === 'object' ? (x as Json).msg : (x as unknown)
      )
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

const UNKNOWN_OUTCOME =
  'No answer from the backend — the action may still be running. Check the balances after the next refresh before retrying.'

async function post(path: string, body?: unknown): Promise<Response> {
  return fetch(`${getApiBaseUrl()}${path}`, {
    method: 'POST',
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  })
}

// =============================================================================
// ACTIONS
// =============================================================================

export function exitConfirmMessage(slippage: number, estimate?: number) {
  return (
    'Exit this position?\n\n' +
    'Matching YES+NO pairs are merged on-chain; everything else is market-sold ' +
    `on Polymarket accepting up to ${slippage}% slippage.` +
    (estimate !== undefined
      ? `\n\nEstimated recovery: ~$${estimate.toFixed(2)} (may be lower on thin books).`
      : '') +
    '\n\nThis cannot be undone.'
  )
}

interface SideExit {
  merged?: number
  sold_wanted?: number
  sold_unwanted?: number
  recovered?: number
  error?: string | null
}

export async function exitPosition(
  positionId: string,
  slippage: number
): Promise<ActionOutcome> {
  let res: Response
  try {
    res = await post(`/positions/${encodeURIComponent(positionId)}/exit`, {
      slippage,
    })
  } catch {
    return { tone: 'warning', message: UNKNOWN_OUTCOME }
  }
  const data = await readJson(res)
  if (res.status >= 500 || (res.ok && !data)) {
    return { tone: 'warning', message: UNKNOWN_OUTCOME }
  }
  if (!res.ok) {
    // 409: another action on this position is running
    return { tone: 'error', message: errorDetail(data, 'Exit failed') }
  }

  const d = data as Json
  const target = (d.target ?? {}) as SideExit
  const cover = (d.cover ?? {}) as SideExit
  const total = typeof d.total_recovered === 'number' ? d.total_recovered : 0
  const recovered = total > 0 ? ` — recovered $${total.toFixed(2)}` : ''
  const message =
    typeof d.message === 'string' && d.message ? d.message : 'Exit finished'

  const details: string[] = []
  if (target.error) details.push(`Target: ${target.error}`)
  if (cover.error) details.push(`Cover: ${cover.error}`)

  const pending =
    isPendingLeg(d) || isPendingLeg(d.target) || isPendingLeg(d.cover)
  if (pending) {
    return {
      tone: 'warning',
      message: SELL_PENDING_MESSAGE + recovered,
      details,
    }
  }
  if (d.success !== true) {
    return { tone: 'error', message: message + recovered, details }
  }
  return {
    tone: details.length ? 'warning' : 'success',
    message: message + recovered,
    details,
  }
}

export async function redeemPosition(
  positionId: string
): Promise<ActionOutcome> {
  let res: Response
  try {
    res = await post(`/positions/${encodeURIComponent(positionId)}/redeem`)
  } catch {
    return { tone: 'warning', message: UNKNOWN_OUTCOME }
  }
  const data = await readJson(res)
  if (res.status >= 500 || (res.ok && !data)) {
    return { tone: 'warning', message: UNKNOWN_OUTCOME }
  }
  if (!res.ok) {
    return { tone: 'error', message: errorDetail(data, 'Redeem failed') }
  }
  const d = data as Json
  const err = typeof d.error === 'string' && d.error ? d.error : null
  if (d.success !== true) {
    return { tone: 'error', message: err || 'Nothing to redeem' }
  }
  const payout = typeof d.payout === 'number' ? d.payout : 0
  return {
    tone: err ? 'warning' : 'success',
    message: `Redeemed $${payout.toFixed(2)}` + (err ? ` (${err})` : ''),
  }
}

export async function removePosition(
  positionId: string
): Promise<ActionOutcome | null> {
  try {
    const res = await fetch(
      `${getApiBaseUrl()}/positions/${encodeURIComponent(positionId)}`,
      { method: 'DELETE' }
    )
    if (res.ok) return null
    const data = await readJson(res)
    return { tone: 'error', message: errorDetail(data, 'Remove failed') }
  } catch {
    return { tone: 'error', message: 'Remove failed: backend unavailable' }
  }
}

export const toneClasses: Record<ActionTone, string> = {
  success: 'bg-emerald/10 border border-emerald/25 text-emerald',
  warning: 'bg-amber/10 border border-amber/25 text-amber',
  error: 'bg-rose/10 border border-rose/25 text-rose',
}

/** Runs one action on a position; the page allows one at a time per position. */
export type RunPositionAction = (
  action: string,
  fn: () => Promise<ActionOutcome | null>
) => Promise<void>
