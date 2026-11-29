'use client'

import {
  useState,
  useEffect,
  useCallback,
  createContext,
  useContext,
  ReactNode,
} from 'react'
import { getApiBaseUrl } from '@/config/api-config'

interface WalletBalances {
  pol: number
  pusd: number
}

interface WalletStatus {
  exists: boolean
  address: string | null
  unlocked: boolean
  balances: WalletBalances | null
  approvals_set: boolean
  relayer_set: boolean
  deposit_wallet_address: string | null
  deposit_wallet_deployed: boolean
}

interface WalletContextValue {
  status: WalletStatus | null
  loading: boolean
  error: string | null
  refresh: () => Promise<void>
  generate: (
    password: string,
    relayerApiKey?: string,
    relayerAddress?: string
  ) => Promise<string>
  importKey: (
    privateKey: string,
    password: string,
    relayerApiKey?: string,
    relayerAddress?: string
  ) => Promise<string>
  setRelayer: (
    relayerApiKey: string,
    relayerAddress: string,
    password: string
  ) => Promise<void>
  unlock: (password: string) => Promise<void>
  lock: () => Promise<void>
  replaceWallet: () => Promise<void>
  deployDepositWallet: () => Promise<void>
  approveContracts: () => Promise<void>
}

const WalletContext = createContext<WalletContextValue | null>(null)

export function WalletProvider({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<WalletStatus | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const apiBase = getApiBaseUrl()

  const refresh = useCallback(async () => {
    try {
      const res = await fetch(`${apiBase}/wallet/status`)
      if (!res.ok) {
        const err = await res.json().catch(() => null)
        throw new Error(err?.detail || 'Failed to fetch wallet status')
      }
      const data = await res.json()
      setStatus(data)
      setError(null)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Unknown error')
    } finally {
      setLoading(false)
    }
  }, [apiBase])

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect -- async fetch: state is set after the await, not during the effect
    refresh()
    const interval = setInterval(refresh, 30000)
    return () => clearInterval(interval)
  }, [refresh])

  const generate = useCallback(
    async (
      password: string,
      relayerApiKey?: string,
      relayerAddress?: string
    ): Promise<string> => {
      const res = await fetch(`${apiBase}/wallet/generate`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          password,
          relayer_api_key: relayerApiKey,
          relayer_address: relayerAddress,
        }),
      })
      if (!res.ok) {
        const err = await res.json().catch(() => ({}))
        throw new Error(err.detail || 'Failed to generate wallet')
      }
      const data = await res.json()
      await refresh()
      return data.address
    },
    [apiBase, refresh]
  )

  const importKey = useCallback(
    async (
      privateKey: string,
      password: string,
      relayerApiKey?: string,
      relayerAddress?: string
    ): Promise<string> => {
      const res = await fetch(`${apiBase}/wallet/import`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          private_key: privateKey,
          password,
          relayer_api_key: relayerApiKey,
          relayer_address: relayerAddress,
        }),
      })
      if (!res.ok) {
        const err = await res.json().catch(() => ({}))
        throw new Error(err.detail || 'Failed to import wallet')
      }
      const data = await res.json()
      await refresh()
      return data.address
    },
    [apiBase, refresh]
  )

  const setRelayer = useCallback(
    async (
      relayerApiKey: string,
      relayerAddress: string,
      password: string
    ): Promise<void> => {
      const res = await fetch(`${apiBase}/wallet/set-relayer`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          relayer_api_key: relayerApiKey,
          relayer_address: relayerAddress,
          password,
        }),
      })
      if (!res.ok) {
        const err = await res.json().catch(() => ({}))
        throw new Error(err.detail || 'Failed to set relayer credentials')
      }
      await refresh()
    },
    [apiBase, refresh]
  )

  const unlock = useCallback(
    async (password: string): Promise<void> => {
      const res = await fetch(`${apiBase}/wallet/unlock`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password }),
      })
      if (!res.ok) {
        const err = await res.json().catch(() => ({}))
        throw new Error(err.detail || 'Invalid password')
      }
      const data = await res.json()
      // Optimistic update - show unlocked immediately, refresh balances in background
      setStatus((prev) =>
        prev ? { ...prev, unlocked: true, address: data.address } : null
      )
      refresh()
    },
    [apiBase, refresh]
  )

  const lock = useCallback(async (): Promise<void> => {
    const res = await fetch(`${apiBase}/wallet/lock`, { method: 'POST' })
    if (!res.ok) {
      const err = await res.json().catch(() => ({}))
      // The key may still be loaded on the backend: re-read the real state
      // instead of showing "Locked".
      refresh()
      throw new Error(err.detail || 'Failed to lock wallet')
    }
    // Show locked right away; the status refresh re-reads balances (slow RPC)
    setStatus((prev) =>
      prev ? { ...prev, unlocked: false, balances: null } : null
    )
    refresh()
  }, [apiBase, refresh])

  // Lost password: the backend renames wallet.enc aside (it isn't deleted),
  // so a new wallet can be generated or imported.
  const replaceWallet = useCallback(async (): Promise<void> => {
    const res = await fetch(`${apiBase}/wallet/replace`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirm: true }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({}))
      throw new Error(err.detail || 'Failed to replace wallet')
    }
    await refresh()
  }, [apiBase, refresh])

  const deployDepositWallet = useCallback(async (): Promise<void> => {
    const res = await fetch(`${apiBase}/wallet/deploy-deposit-wallet`, {
      method: 'POST',
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({}))
      throw new Error(err.detail || 'Failed to deploy deposit wallet')
    }
    await refresh()
  }, [apiBase, refresh])

  const approveContracts = useCallback(async (): Promise<void> => {
    const res = await fetch(`${apiBase}/wallet/approve-contracts`, {
      method: 'POST',
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({}))
      throw new Error(err.detail || 'Failed to approve contracts')
    }
    await refresh()
  }, [apiBase, refresh])

  return (
    <WalletContext.Provider
      value={{
        status,
        loading,
        error,
        refresh,
        generate,
        importKey,
        setRelayer,
        unlock,
        lock,
        replaceWallet,
        deployDepositWallet,
        approveContracts,
      }}
    >
      {children}
    </WalletContext.Provider>
  )
}

export function useWallet(): WalletContextValue {
  const context = useContext(WalletContext)
  if (!context) {
    throw new Error('useWallet must be used within a WalletProvider')
  }
  return context
}
