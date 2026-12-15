// Runtime registry for the public URL of the CCTV stream server (scripts/live_server.py).
// The stream server registers whatever tunnel URL it is currently reachable on
// (ngrok, Cloudflare, Tailscale, ...) so the web app never needs a rebuild when it changes.
//
// The URL is held in memory only: live_server.py re-registers on a short interval,
// so a backend restart heals itself within a minute.

let current = null // { url, updatedAt }

// The frontend sends admin tokens to this URL, so only a holder of the shared
// secret may change it. Without a secret configured the endpoint stays disabled.
function secretOk(req) {
  const secret = process.env.EVENTS_INGEST_SECRET
  if (!secret) return false
  return (req.headers['x-events-secret'] || req.body?.secret) === secret
}

function normalizeUrl(value) {
  let parsed
  try {
    parsed = new URL(String(value || '').trim())
  } catch {
    return null
  }
  const local = ['localhost', '127.0.0.1', '[::1]'].includes(parsed.hostname)
  if (parsed.protocol !== 'https:' && !(parsed.protocol === 'http:' && local)) return null
  if (parsed.username || parsed.password) return null
  return parsed.origin
}

function registerStreamUrlRoutes(app) {
  app.get('/api/stream-url', (_req, res) => {
    res.setHeader('Cache-Control', 'no-store')
    res.json(current || { url: null, updatedAt: null })
  })

  app.put('/api/stream-url', (req, res) => {
    if (!process.env.EVENTS_INGEST_SECRET) {
      return res.status(503).json({ error: 'EVENTS_INGEST_SECRET is not set on the backend' })
    }
    if (!secretOk(req)) return res.status(401).json({ error: 'Unauthorized' })
    const url = normalizeUrl(req.body?.url)
    if (!url) return res.status(400).json({ error: 'url must be an https:// origin' })
    if (!current || current.url !== url) console.log(`[stream-url] now ${url}`)
    current = { url, updatedAt: new Date().toISOString() }
    res.json(current)
  })
}

module.exports = { registerStreamUrlRoutes, normalizeUrl }
