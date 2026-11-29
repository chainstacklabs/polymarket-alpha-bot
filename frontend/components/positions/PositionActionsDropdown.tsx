'use client'

import { useState, useRef, useEffect } from 'react'
import { getOrderSettings } from '@/components/OrderSettings'
import type { Position } from '@/app/positions/page'
import {
  exitConfirmMessage,
  exitPosition,
  positionHasTokens,
  positionSelling,
  redeemPosition,
  toneClasses,
  type ActionOutcome,
  type RunPositionAction,
} from './positionActions'

interface PositionActionsDropdownProps {
  position: Position
  busyAction: string | null
  outcome: ActionOutcome | null
  runAction: RunPositionAction
}

export function PositionActionsDropdown({
  position: p,
  busyAction,
  outcome,
  runAction,
}: PositionActionsDropdownProps) {
  const [open, setOpen] = useState(false)
  const dropdownRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const handleClickOutside = (e: MouseEvent) => {
      if (
        dropdownRef.current &&
        !dropdownRef.current.contains(e.target as Node)
      ) {
        setOpen(false)
      }
    }
    if (open) document.addEventListener('mousedown', handleClickOutside)
    return () => document.removeEventListener('mousedown', handleClickOutside)
  }, [open])

  const hasTokens = positionHasTokens(p)
  const selling = positionSelling(p)
  const blocked = !!busyAction || selling

  const handleExit = () => {
    const { slippage } = getOrderSettings()
    if (!window.confirm(exitConfirmMessage(slippage))) return
    runAction('exit', () => exitPosition(p.position_id, slippage))
  }

  const handleRedeem = () => {
    runAction('redeem', () => redeemPosition(p.position_id))
  }

  return (
    <div className="relative" ref={dropdownRef}>
      <button
        onClick={() => setOpen(!open)}
        className="p-1 text-text-muted hover:text-text-primary rounded hover:bg-surface-elevated transition-colors"
      >
        {busyAction ? (
          <span className="block w-4 h-4 border-2 border-current border-t-transparent rounded-full animate-spin" />
        ) : (
          <svg className="w-4 h-4" fill="currentColor" viewBox="0 0 24 24">
            <circle cx="12" cy="6" r="2" />
            <circle cx="12" cy="12" r="2" />
            <circle cx="12" cy="18" r="2" />
          </svg>
        )}
      </button>

      {open && (
        <div className="absolute right-0 top-full mt-1 w-64 bg-surface-elevated border border-border rounded-lg shadow-xl z-50 py-1">
          {outcome && (
            <div
              className={`mx-2 my-1 px-2 py-1.5 rounded text-xs ${toneClasses[outcome.tone]}`}
            >
              <p>{outcome.message}</p>
              {outcome.details?.map((d) => (
                <p key={d} className="mt-0.5 opacity-80">
                  {d}
                </p>
              ))}
            </div>
          )}
          {selling && !busyAction && (
            <div className="px-3 py-2 text-xs text-amber border-b border-border">
              A sell is running on Polymarket for this position
            </div>
          )}

          <button
            onClick={handleExit}
            disabled={!hasTokens || blocked}
            className="w-full px-3 py-2 text-left text-sm hover:bg-surface disabled:opacity-50 disabled:cursor-not-allowed flex items-center justify-between"
          >
            <span>
              {busyAction === 'exit' ? 'Exiting...' : 'Exit Position'}
            </span>
            {busyAction === 'exit' && (
              <span className="w-3 h-3 border border-current border-t-transparent rounded-full animate-spin" />
            )}
          </button>

          <button
            onClick={handleRedeem}
            disabled={!hasTokens || blocked}
            title="Claim pUSD for legs whose market has resolved"
            className="w-full px-3 py-2 text-left text-sm hover:bg-surface disabled:opacity-50 disabled:cursor-not-allowed flex items-center justify-between"
          >
            <span>
              {busyAction === 'redeem' ? 'Redeeming...' : 'Redeem Resolved'}
            </span>
            {busyAction === 'redeem' && (
              <span className="w-3 h-3 border border-current border-t-transparent rounded-full animate-spin" />
            )}
          </button>

          <div className="border-t border-border my-1" />

          <a
            href={`https://polymarket.com/event/${p.target_group_slug}`}
            target="_blank"
            rel="noopener noreferrer"
            className="w-full px-3 py-2 text-left text-sm hover:bg-surface flex items-center justify-between text-text-secondary"
          >
            <span>View on Polymarket</span>
            <span>↗</span>
          </a>
        </div>
      )}
    </div>
  )
}
