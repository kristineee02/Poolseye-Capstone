import { useCallback, useEffect, useRef, useState } from 'react'
import EventRow from './EventRow'
import SnapshotModal from './SnapshotModal'
import { Icon } from '../ui/Icon'
import { STREAM_BASE, streamHeaders } from '../../config'
import './LiveEventLogPanel.css'

const EVENTS_URL = `${STREAM_BASE}/events`
const POLL_MS = 1500
const MAX_VISIBLE = 40

// A digest keeps its id while it is updated and when it clears, so the id alone
// does not identify one log entry.
const entryKey = (evt) => `${evt.id}:${evt.ts ?? ''}:${evt.status ?? ''}`

export default function LiveEventLogPanel({ onNewAlert, liveData }) {
  const [internalState, setInternalState] = useState({
    events: [],
    online: false,
    error: '',
    peopleCount: 0,
  })
  const [openId, setOpenId] = useState(null)
  const seenIds = useRef(new Set())
  const primed = useRef(false)
  const listRef = useRef(null)
  const managed = Boolean(liveData)

  const events = managed ? (liveData.events || []) : internalState.events
  const online = managed ? Boolean(liveData.online) : internalState.online
  const error = managed ? (liveData.error || '') : internalState.error
  const peopleCount = managed ? (liveData.peopleCount || 0) : internalState.peopleCount

  const trackSeenAlerts = useCallback((next) => {
    // Events already in the log when the page opens are history, not new alerts.
    for (const evt of next) {
      const key = entryKey(evt)
      if (seenIds.current.has(key)) continue
      seenIds.current.add(key)
      if (primed.current && evt.is_alert && typeof onNewAlert === 'function') {
        onNewAlert(evt)
      }
    }
    primed.current = true
    // Cap memory of seen ids
    if (seenIds.current.size > 200) {
      const keep = next.map(entryKey)
      seenIds.current = new Set(keep)
    }
  }, [onNewAlert])

  const poll = useCallback(async () => {
    try {
      const res = await fetch(EVENTS_URL, { cache: 'no-store', headers: streamHeaders })
      if (!res.ok) throw new Error(`HTTP ${res.status}`)
      const data = await res.json()
      const next = Array.isArray(data.events) ? data.events : []
      trackSeenAlerts(next)
      setInternalState({
        events: next.slice(0, MAX_VISIBLE),
        online: Boolean(data.stream_online ?? data.ok),
        error: '',
        peopleCount: Array.isArray(data.people) ? data.people.length : 0,
      })
    } catch {
      setInternalState((prev) => ({
        ...prev,
        online: false,
        error: 'Live event feed offline — start scripts/live_server.py',
      }))
    }
  }, [trackSeenAlerts])

  useEffect(() => {
    if (managed) {
      trackSeenAlerts(events)
      return undefined
    }
    poll()
    const id = setInterval(poll, POLL_MS)
    return () => clearInterval(id)
  }, [managed, events, poll, trackSeenAlerts])

  const handleRefresh = managed ? (liveData.onRefresh || (() => {})) : poll

  // Looked up on every poll so the clip appears in the viewer once it finishes saving
  const withMedia = events.filter((e) => e.snapshot_uri || e.clip_uri)
  const openIndex = withMedia.findIndex((e) => e.id === openId)
  const openEvent = openIndex >= 0 ? withMedia[openIndex] : null

  return (
    <div className="panel live-event-log">
      <div className="panel-head live-event-log-head">
        <div className="live-event-log-title">
          <h3>Event log</h3>
          <span className={`live-event-pill ${online ? 'on' : 'off'}`}>
            {online ? '● LIVE' : '○ OFFLINE'}
          </span>
        </div>
        <div className="live-event-log-meta">
          <span>{peopleCount} tracked</span>
          <span>{events.length} events</span>
          <button type="button" className="live-event-refresh" onClick={handleRefresh} title="Refresh now">
            <Icon.Refresh />
          </button>
        </div>
      </div>

      {error && <div className="live-event-error">{error}</div>}

      <div className="live-event-scroll" ref={listRef}>
        {events.length === 0 && !error ? (
          <div className="live-event-empty">
            Waiting for zone crossings… enter Red or Orange from Yellow to generate an alert.
          </div>
        ) : (
          events.map((event) => (
            <EventRow key={entryKey(event)} event={event} showStatus onOpen={(e) => setOpenId(e.id)} />
          ))
        )}
      </div>

      {openEvent ? (
        <SnapshotModal
          event={openEvent}
          events={withMedia}
          onClose={() => setOpenId(null)}
          onSelect={(e) => setOpenId(e.id)}
          onPrev={() => setOpenId(withMedia[openIndex - 1]?.id ?? openId)}
          onNext={() => setOpenId(withMedia[openIndex + 1]?.id ?? openId)}
          hasPrev={openIndex > 0}
          hasNext={openIndex < withMedia.length - 1}
        />
      ) : null}
    </div>
  )
}
