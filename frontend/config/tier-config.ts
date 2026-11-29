// =============================================================================
// RETURN STYLING - Color mapping for net expected return after fees
// =============================================================================

import type { Portfolio } from '@/types/portfolio'

/** Net expected return after fees: expected_profit / total_cost. */
export const netReturn = (p: Portfolio): number =>
  p.net_return ?? (p.total_cost > 0 ? p.expected_profit / p.total_cost : 0)

export const getReturnBg = (ret: number): string => {
  if (ret >= 0.03) return 'bg-emerald'
  if (ret >= 0.01) return 'bg-cyan'
  if (ret > 0) return 'bg-amber'
  return 'bg-text-muted'
}
