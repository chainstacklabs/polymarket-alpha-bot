/**
 * Catch-all API proxy route.
 * Forwards all /api/* requests to the backend at localhost:8000/*
 * This avoids CORS issues with Safari and other strict browsers.
 */

import { NextRequest, NextResponse } from 'next/server'

const BACKEND_URL = process.env.BACKEND_URL || 'http://localhost:8000'
const BACKEND_ORIGIN = new URL(BACKEND_URL).origin

// Trades (split + sell on two markets) can take a while; anything longer is
// treated as a lost connection and surfaces as 504.
const UPSTREAM_TIMEOUT_MS = 180_000

// Hop-by-hop headers (RFC 9110 §7.6.1) describe one connection and must not be
// forwarded. `host` is set by fetch from the target URL.
const HOP_BY_HOP = new Set([
  'connection',
  'keep-alive',
  'proxy-authenticate',
  'proxy-authorization',
  'proxy-connection',
  'te',
  'trailer',
  'transfer-encoding',
  'upgrade',
  'host',
])

function filterHeaders(source: Headers, extraSkip: string[] = []): Headers {
  // Headers named in `Connection` are hop-by-hop too.
  const skip = new Set([...HOP_BY_HOP, ...extraSkip])
  const connection = source.get('connection')
  if (connection) {
    for (const name of connection.split(',')) {
      skip.add(name.trim().toLowerCase())
    }
  }
  const out = new Headers()
  source.forEach((value, key) => {
    if (!skip.has(key.toLowerCase())) out.set(key, value)
  })
  return out
}

/**
 * Next decodes catch-all segments, so `%2F` arrives as `/`. A segment with a
 * slash, backslash or dot-segment could make `new URL()` resolve to another
 * host (`//evil.example/x`) or escape the path, so reject those outright.
 */
function isSafeSegment(segment: string): boolean {
  return (
    segment.length > 0 &&
    !segment.includes('/') &&
    !segment.includes('\\') &&
    segment !== '.' &&
    segment !== '..'
  )
}

async function proxyRequest(request: NextRequest, path: string[]) {
  if (!path.every(isSafeSegment)) {
    return NextResponse.json({ detail: 'Invalid API path' }, { status: 400 })
  }

  const backendPath = '/' + path.map(encodeURIComponent).join('/')
  const url = new URL(backendPath, BACKEND_URL)
  if (url.origin !== BACKEND_ORIGIN) {
    return NextResponse.json({ detail: 'Invalid API path' }, { status: 400 })
  }

  // Forward query params
  request.nextUrl.searchParams.forEach((value, key) => {
    url.searchParams.append(key, value)
  })

  const headers = filterHeaders(request.headers, ['content-length'])

  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), UPSTREAM_TIMEOUT_MS)

  try {
    const response = await fetch(url.toString(), {
      method: request.method,
      headers,
      body:
        request.method !== 'GET' && request.method !== 'HEAD'
          ? await request.text()
          : undefined,
      signal: controller.signal,
    })

    // Next.js re-encodes the body, so drop the upstream encoding/length too.
    const responseHeaders = filterHeaders(response.headers, [
      'content-encoding',
      'content-length',
    ])

    return new NextResponse(response.body, {
      status: response.status,
      statusText: response.statusText,
      headers: responseHeaders,
    })
  } catch (error) {
    if (controller.signal.aborted) {
      console.error('Proxy timeout:', url.pathname)
      return NextResponse.json(
        { detail: 'Backend did not answer in time' },
        { status: 504 }
      )
    }
    console.error('Proxy error:', error)
    return NextResponse.json(
      { detail: 'Backend unavailable', error: 'Backend unavailable' },
      { status: 502 }
    )
  } finally {
    clearTimeout(timer)
  }
}

type RouteContext = { params: Promise<{ path?: string[] }> }

async function handler(request: NextRequest, { params }: RouteContext) {
  const { path } = await params
  return proxyRequest(request, path || [])
}

export const GET = handler
export const POST = handler
export const PUT = handler
export const DELETE = handler
export const PATCH = handler
