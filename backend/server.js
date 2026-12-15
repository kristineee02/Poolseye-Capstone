require('dotenv').config()
const express = require('express')
const cors = require('cors')
const jwt = require('jsonwebtoken')
const { initDb } = require('./db')
const geofence = require('./geofence')
const { registerLifeguardRoutes } = require('./lifeguards')
const { registerBroadcastRoutes } = require('./broadcast')
const { registerMobileAuthRoutes } = require('./mobileAuth')
const { registerMobileEventRoutes } = require('./mobileEvents')
const { MEDIA_DIR, MEDIA_ROUTE, registerEventRoutes, removeLegacyDemoEvents } = require('./events')
const { useCloudinary } = require('./mediaStorage')
const { startEscalation } = require('./dispatch')
const { registerAdminAuthRoutes } = require('./adminAuth')
const { registerAnalyticsRoutes } = require('./analytics')
const { registerCameraSettingsRoutes, seedCameraSettings } = require('./cameraSettings')
const { registerOperatingHoursRoutes, seedOperatingHours } = require('./operatingHours')
const { registerAlarmRoutes } = require('./alarm')
const { registerDataManagementRoutes } = require('./dataManagement')
const { addAlertClient } = require('./alertSync')
const { registerStreamUrlRoutes } = require('./streamUrl')

const app = express()
const PORT = process.env.PORT || 4000
const HOST = process.env.HOST || '0.0.0.0'

if (!process.env.JWT_SECRET) {
  console.warn('Warning: JWT_SECRET is not set. Using insecure dev default.')
  process.env.JWT_SECRET = 'poolseye-dev-secret-change-me'
}

function isAllowedOrigin(origin) {
  if (!origin) return true
  if (origin.startsWith('http://localhost:')) return true
  if (origin.startsWith('http://127.0.0.1:')) return true
  if (/^http:\/\/192\.168\.\d+\.\d+(:\d+)?$/.test(origin)) return true
  if (/^http:\/\/10\.\d+\.\d+\.\d+(:\d+)?$/.test(origin)) return true
  if (/^exp:\/\//.test(origin)) return true

  // Production frontends (Vercel, Netlify, custom domain)
  const allowed = (process.env.FRONTEND_ORIGIN || '')
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean)
  if (allowed.includes(origin)) return true

  return false
}

app.use(cors({
  origin(origin, callback) {
    if (isAllowedOrigin(origin)) {
      callback(null, true)
    } else {
      callback(new Error('Not allowed by CORS'))
    }
  },
  credentials: true,
  methods: ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'],
  allowedHeaders: ['Content-Type', 'Authorization'],
  exposedHeaders: ['Content-Disposition', 'Content-Length', 'X-Backup-Id', 'X-Backup-Sha256', 'X-Backup-Size'],
}))
// Profile photos are sent as base64 data URLs (2 MB image ≈ 2.7 MB encoded)
app.use(express.json({ limit: '4mb' }))
// Alert snapshots and clips; file names are random UUIDs, so they can't be guessed or listed
app.use(MEDIA_ROUTE, express.static(MEDIA_DIR, { maxAge: '7d', index: false }))

function adminRequired(req, res, next) {
  try {
    const header = req.headers.authorization || ''
    const token = header.startsWith('Bearer ') ? header.slice(7) : null
    if (!token) return res.status(401).json({ error: 'Unauthorized' })
    req.user = jwt.verify(token, process.env.JWT_SECRET)
    if (req.user?.role !== 'admin') {
      return res.status(403).json({ error: 'Admin access only' })
    }
    next()
  } catch {
    res.status(401).json({ error: 'Unauthorized' })
  }
}

let db

// Server-sent invalidations let the read-only admin dashboard refresh as soon
// as a lifeguard acknowledges, responds, resolves, or reports a false alarm.
app.get('/api/events/stream', (req, res) => {
  try {
    const token = String(req.query.token || '')
    const user = jwt.verify(token, process.env.JWT_SECRET)
    if (user?.role !== 'admin') return res.status(403).json({ error: 'Admin access only' })
    res.setHeader('Content-Type', 'text/event-stream')
    res.setHeader('Cache-Control', 'no-cache, no-transform')
    res.setHeader('Connection', 'keep-alive')
    res.setHeader('X-Accel-Buffering', 'no')
    res.flushHeaders?.()
    const remove = addAlertClient(res)
    const heartbeat = setInterval(() => res.write(': ping\n\n'), 15000)
    req.on('close', () => { clearInterval(heartbeat); remove() })
  } catch {
    res.status(401).json({ error: 'Unauthorized' })
  }
})

// Mobile uses the same invalidation stream when EventSource is available and
// retains polling as a reconnect/offline fallback.
app.get('/api/mobile/events/stream', (req, res) => {
  try {
    const token = String(req.query.token || '')
    const user = jwt.verify(token, process.env.JWT_SECRET)
    if (user?.aud !== 'lifeguard') return res.status(403).json({ error: 'Lifeguard access only' })
    res.setHeader('Content-Type', 'text/event-stream')
    res.setHeader('Cache-Control', 'no-cache, no-transform')
    res.setHeader('Connection', 'keep-alive')
    res.setHeader('X-Accel-Buffering', 'no')
    res.flushHeaders?.()
    const remove = addAlertClient(res)
    const heartbeat = setInterval(() => res.write(': ping\n\n'), 15000)
    req.on('close', () => { clearInterval(heartbeat); remove() })
  } catch {
    res.status(401).json({ error: 'Unauthorized' })
  }
})

app.get('/api/geofence', async (req, res) => {
  try {
    const cameraId = String(req.query.cameraId || geofence.DEFAULT_CAMERA)
    const payload = await geofence.readLayout(db, cameraId)
    if (!payload) return res.status(404).json({ error: 'Geofence layout not found' })
    res.json(payload)
  } catch (err) {
    console.error(err)
    res.status(500).json({ error: 'Failed to load geofence' })
  }
})

app.get('/api/geofence/live', (req, res) => {
  const cameraId = String(req.query.cameraId || geofence.DEFAULT_CAMERA)
  const payload = geofence.getLiveState(cameraId)
  if (!payload) return res.status(404).json({ error: 'Geofence layout not found' })
  res.json(payload)
})

app.get('/api/geofence/stream', (req, res) => {
  const cameraId = String(req.query.cameraId || geofence.DEFAULT_CAMERA)
  const origin = req.headers.origin
  if (origin) res.setHeader('Access-Control-Allow-Origin', origin)
  res.setHeader('Content-Type', 'text/event-stream')
  res.setHeader('Cache-Control', 'no-cache, no-transform')
  res.setHeader('Connection', 'keep-alive')
  res.setHeader('X-Accel-Buffering', 'no')
  if (typeof res.flushHeaders === 'function') res.flushHeaders()

  const current = geofence.getLiveState(cameraId)
  if (current) res.write(`data: ${JSON.stringify(current)}\n\n`)

  const remove = geofence.addSseClient(res, cameraId)
  const heartbeat = setInterval(() => {
    try { res.write(': ping\n\n') } catch { /* closed */ }
  }, 15000)

  req.on('close', () => {
    clearInterval(heartbeat)
    remove()
  })
})

app.put('/api/geofence/live', adminRequired, async (req, res) => {
  try {
    const cameraId = String(req.body?.cameraId || geofence.DEFAULT_CAMERA)
    const payload = await geofence.writeLayout(db, cameraId, req.body?.zones, { persist: false })
    payload.clientId = req.body?.clientId || null
    geofence.setLiveState(payload)
    geofence.broadcast(payload)
    res.json(payload)
  } catch (err) {
    const status = err.status || 500
    if (status === 500) console.error(err)
    res.status(status).json({ error: err.message || 'Failed to update live geofence' })
  }
})

app.put('/api/geofence', adminRequired, async (req, res) => {
  try {
    const cameraId = String(req.body?.cameraId || geofence.DEFAULT_CAMERA)
    const payload = await geofence.writeLayout(db, cameraId, req.body?.zones, { persist: true })
    payload.clientId = req.body?.clientId || null
    geofence.setLiveState(payload)
    geofence.broadcast(payload)
    res.json(payload)
  } catch (err) {
    const status = err.status || 500
    if (status === 500) console.error(err)
    res.status(status).json({ error: err.message || 'Failed to save geofence' })
  }
})

initDb()
  .then(async (database) => {
    db = database
    registerStreamUrlRoutes(app)
    registerAdminAuthRoutes(app, db)
    registerLifeguardRoutes(app, db, adminRequired)
    registerBroadcastRoutes(app, db, adminRequired)
    registerMobileAuthRoutes(app, db)
    registerMobileEventRoutes(app, db)
    registerEventRoutes(app, db, adminRequired)
    registerAnalyticsRoutes(app, db, adminRequired)
    registerCameraSettingsRoutes(app, db, adminRequired)
    registerOperatingHoursRoutes(app, db, adminRequired)
    registerAlarmRoutes(app, db, adminRequired)
    registerDataManagementRoutes(app, db, adminRequired)
    await geofence.seedGeofence(db, geofence.DEFAULT_CAMERA)
    await geofence.seedGeofence(db, 'UPLOAD')
    await seedCameraSettings(db)
    await seedOperatingHours(db)
    await removeLegacyDemoEvents(db)
    startEscalation(db)
    app.listen(PORT, HOST, () => {
      console.log(`Backend running on http://${HOST === '0.0.0.0' ? 'localhost' : HOST}:${PORT}`)
      if (HOST === '0.0.0.0') {
        console.log('Mobile devices: use your PC LAN IP, e.g. http://192.168.x.x:' + PORT)
      }
      if (!useCloudinary()) {
        console.log(`[media] CLOUDINARY_URL not set — event snapshots and clips are saved to ${MEDIA_DIR}`)
      }
    })
  })
  .catch((err) => {
    console.error('Failed to start backend:', err)
    process.exit(1)
  })
