'use client'

import { useCallback, useState } from 'react'
import type { Position } from '@/app/positions/page'
import { PositionExpandedDetails } from './PositionExpandedDetails'
import { PositionActionsDropdown } from './PositionActionsDropdown'
import { getRowStatus, type ActionOutcome } from './positionActions'

interface PositionTableRowProps {
  position: Position
  onRefresh: () => void
  busyAction: string | null
  onBeginAction: (positionId: string, action: string) => boolean
  onEndAction: (positionId: string) => void
}

function formatRelativeTime(isoString: string): string {
  const date = new Date(isoString)
  const now = new Date()
  const diffMs = now.getTime() - date.getTime()
  const diffMins = Math.floor(diffMs / 60000)
  const diffHours = Math.floor(diffMins / 60)
  const diffDays = Math.floor(diffHours / 24)

  if (diffMins < 1) return 'now'
  if (diffMins < 60) return `${diffMins}m`
  if (diffHours < 24) return `${diffHours}h`
  if (diffDays < 7) return `${diffDays}d`
  return date.toLocaleDateString()
}

export function PositionTableRow({
  position: p,
  onRefresh,
  busyAction,
  onBeginAction,
  onEndAction,
}: PositionTableRowProps) {
  const [expanded, setExpanded] = useState(false)
  // Last action result, kept per row so it survives polling refreshes
  const [outcome, setOutcome] = useState<ActionOutcome | null>(null)
  const status = getRowStatus(p)
  const positionId = p.position_id

  const runAction = useCallback(
    async (action: string, fn: () => Promise<ActionOutcome | null>) => {
      if (!onBeginAction(positionId, action)) return
      setOutcome(null)
      try {
        setOutcome(await fn())
      } finally {
        onEndAction(positionId)
        onRefresh()
      }
    },
    [positionId, onBeginAction, onEndAction, onRefresh]
  )

  return (
    <>
      <tr
        className={`group cursor-pointer hover:bg-surface-hover transition-colors border-l-2 ${status.border || 'border-l-transparent'}`}
        onClick={() => setExpanded(!expanded)}
      >
        {/* Status */}
        <td className="px-3 py-2.5">
          <span className={`text-base ${status.color}`} title={status.title}>
            {status.icon}
          </span>
        </td>

        {/* Position */}
        <td className="px-3 py-2.5 max-w-0">
          <div className="flex items-center gap-2 min-w-0">
            <span
              className={`text-[10px] font-mono px-1.5 py-0.5 rounded shrink-0 ${
                p.target_position === 'YES'
                  ? 'bg-emerald/15 text-emerald'
                  : 'bg-rose/15 text-rose'
              }`}
            >
              {p.target_position}
            </span>
            <span
              className="text-sm text-text-primary truncate"
              title={p.target_question}
            >
              {p.target_question}
            </span>
          </div>
        </td>

        {/* Tokens */}
        <td className="px-3 py-2.5">
          <span className="text-sm font-mono text-text-secondary">
            {p.target_balance.toFixed(1)} / {p.cover_balance.toFixed(1)}
          </span>
        </td>

        {/* Entry */}
        <td className="px-3 py-2.5">
          <span
            className="text-sm font-mono text-text-secondary"
            title={
              p.cost_estimated
                ? 'Estimated from entry prices (opened before sale proceeds were recorded)'
                : undefined
            }
          >
            {p.cost_estimated ? '~' : ''}$
            {(p.entry_net_cost ?? p.entry_total_cost).toFixed(2)}
          </span>
        </td>

        {/* Value */}
        <td className="px-3 py-2.5">
          <span className="text-sm font-mono text-text-primary">
            ${p.current_value.toFixed(2)}
          </span>
        </td>

        {/* P&L */}
        {/* TODO(fees): Add target_fee_rate_display badge here once the field is
            threaded through LivePosition → PositionResponse → Position type.
            Backend already subtracts exit fees from unrealized P&L. */}
        <td className="px-3 py-2.5">
          <div>
            <span
              className={`text-sm font-mono font-medium ${p.pnl >= 0 ? 'text-emerald' : 'text-rose'}`}
            >
              {p.pnl >= 0 ? '+' : ''}${p.pnl.toFixed(2)}
            </span>
            <span
              className={`text-[10px] font-mono ml-1 ${p.pnl >= 0 ? 'text-emerald/70' : 'text-rose/70'}`}
            >
              ({p.pnl_pct >= 0 ? '+' : ''}
              {p.pnl_pct.toFixed(0)}%)
            </span>
          </div>
        </td>

        {/* Age */}
        <td className="px-3 py-2.5">
          <span className="text-xs text-text-muted">
            {formatRelativeTime(p.entry_time)}
          </span>
        </td>

        {/* Actions */}
        <td className="px-3 py-2.5" onClick={(e) => e.stopPropagation()}>
          <PositionActionsDropdown
            position={p}
            busyAction={busyAction}
            outcome={outcome}
            runAction={runAction}
          />
        </td>
      </tr>

      {/* Expanded row */}
      {expanded && (
        <tr>
          <td colSpan={8} className="p-0">
            <PositionExpandedDetails
              position={p}
              busyAction={busyAction}
              outcome={outcome}
              runAction={runAction}
            />
          </td>
        </tr>
      )}
    </>
  )
}
