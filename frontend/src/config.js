
export const API_BASE = (import.meta.env.VITE_API_URL || 'http://localhost:4000').replace(/\/$/, '')

// The stream server registers its current public (tunnel) URL with the backend, so
// the app picks up a new ngrok / Cloudflare / Tailscale URL without a rebuild.
// VITE_STREAM_URL is only the fallback when nothing is registered or the lookup fails.
async function resolveStreamBase() {
  const fallback = (import.meta.env.VITE_STREAM_URL || 'http://localhost:8000').replace(/\/$/, '')
  try {
    const res = await fetch(`${API_BASE}/api/stream-url`, {
      cache: 'no-store',
      signal: AbortSignal.timeout(4000),
    })
    if (res.ok) {
      const data = await res.json()
      if (typeof data?.url === 'string' && /^https?:\/\//.test(data.url)) {
        return data.url.replace(/\/$/, '')
      }
    }
  } catch {
    // backend asleep or unreachable: use the build-time fallback
  }
  return fallback
}

// Top-level await: every module that imports STREAM_BASE waits until it is resolved.
export const STREAM_BASE = await resolveStreamBase()
export const streamHeaders = { 'ngrok-skip-browser-warning': 'true' }

// Alert snapshots and clips are stored by the backend as paths like /media/<file>
export function mediaUrl(uri) {
  if (!uri) return null
  return uri.startsWith('/') ? `${API_BASE}${uri}` : uri
}
