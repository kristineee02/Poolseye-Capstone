import { useCallback, useEffect, useRef, useState } from 'react'
import CameraPanel from '../components/camera/CameraPanel'
import DrowningIndicatorsPanel from '../components/camera/DrowningIndicatorsPanel'
import LiveEventLogPanel from '../components/history/LiveEventLogPanel'
import RightRail from '../components/layout/RightRail'
import { useToast, ToastContainer } from '../components/ui/Toast'
import { StatusModal, useStatusModal } from '../components/ui/Modal'
import { STREAM_BASE, streamHeaders } from '../config'
import './LiveMonitoringPage.css'
import { Icon } from '../components/ui/Icon'

const OFFLINE_NOTICE_KEY = 'poolseye.live.offlineNoticeShown'
const EVENTS_URL = `${STREAM_BASE}/events`
const EVENTS_POLL_MS = 1500
const MAX_LIVE_EVENTS = 40

function offlineNoticeShown() {
  try {
    return sessionStorage.getItem(OFFLINE_NOTICE_KEY) === '1'
  } catch {
    return false
  }
}

function setOfflineNoticeShown(shown) {
  try {
    if (shown) sessionStorage.setItem(OFFLINE_NOTICE_KEY, '1')
    else sessionStorage.removeItem(OFFLINE_NOTICE_KEY)
  } catch {
    // storage unavailable (private mode); the notice may show again next visit
  }
}

export default function LiveMonitoringPage({ onNavigate }) {
  const { toasts, addToast, removeToast } = useToast()
  const { status, showStatus, closeStatus } = useStatusModal()
  const cameraRef = useRef(null)
  const [cameraBusy, setCameraBusy] = useState(false)
  const [liveState, setLiveState] = useState({
    online: false,
    error: '',
    events: [],
    peopleCount: 0,
    drowningIndicators: [],
    drowningHoldSec: 5.0,
  })

  const pollLiveEvents = useCallback(async () => {
    try {
      const res = await fetch(EVENTS_URL, { cache: 'no-store', headers: streamHeaders })
      if (!res.ok) throw new Error(`HTTP ${res.status}`)
      const data = await res.json()
      const nextEvents = Array.isArray(data.events) ? data.events : []
      const nextIndicators = Array.isArray(data.drowning_indicators) ? data.drowning_indicators : []
      setLiveState({
        online: Boolean(data.stream_online ?? data.ok),
        error: '',
        events: nextEvents.slice(0, MAX_LIVE_EVENTS),
        peopleCount: Array.isArray(data.people) ? data.people.length : 0,
        drowningIndicators: nextIndicators,
        drowningHoldSec: Number(data.drowning_hold_sec ?? 5.0) || 5.0,
      })
    } catch {
      setLiveState((prev) => ({
        ...prev,
        online: false,
        error: 'Live event feed offline — start scripts/live_server.py',
      }))
    }
  }, [])

  useEffect(() => {
    pollLiveEvents()
    const id = setInterval(pollLiveEvents, EVENTS_POLL_MS)
    return () => clearInterval(id)
  }, [pollLiveEvents])

  useEffect(() => {
    // Shown once per browser session; reset when the stream server is reachable again
    const timeout = setTimeout(() => {
      fetch(`${STREAM_BASE}/health`, { cache: 'no-store', headers: streamHeaders })
        .then((res) => {
          if (res.ok) setOfflineNoticeShown(false)
        })
        .catch(() => {
          if (offlineNoticeShown()) return
          setOfflineNoticeShown(true)
          showStatus({
            tone: 'warning',
            title: 'CCTV feed offline',
            message: 'The CCTV service could not be reached. Your Wi-Fi may be weak or unstable, the CCTV computer may be offline, or the stream service may not be running. Check the connection, then use the reconnect button on the camera feed.',
          })
        })
    }, 2500)
    return () => clearTimeout(timeout)
  }, [showStatus])

  return (
    <div className="page">
      <ToastContainer toasts={toasts} removeToast={removeToast} />
      <StatusModal status={status} onClose={closeStatus} />

      <div className="pagehead live-pagehead">
        <div>
          <h1>Live Monitoring</h1>
          <div className="sub">Main Pool · Live CCTV</div>
        </div>
        <div className="pagehead-right">
          {onNavigate ? (
            <button className="live-head-btn" type="button" onClick={() => onNavigate('history')}>
              <Icon.FileSearch /> Event View
            </button>
          ) : null}
          <button
            className="btn-primary live-head-btn"
            type="button"
            onClick={() => cameraRef.current?.openUpload()}
            disabled={cameraBusy}
            title="Upload a video to run through detection in place of the CCTV feed"
          >
            <Icon.Upload /> Upload Video
          </button>
        </div>
      </div>

      <div className="live-grid">
        <div className="live-main">
          <CameraPanel ref={cameraRef} onNotify={addToast} onUploadingChange={setCameraBusy} />
          <DrowningIndicatorsPanel
            indicators={liveState.drowningIndicators}
            holdSec={liveState.drowningHoldSec}
            peopleCount={liveState.peopleCount}
            online={liveState.online}
            error={liveState.error}
            onRefresh={pollLiveEvents}
          />
          <LiveEventLogPanel
            liveData={{
              online: liveState.online,
              error: liveState.error,
              events: liveState.events,
              peopleCount: liveState.peopleCount,
              onRefresh: pollLiveEvents,
            }}
          />
        </div>
        <RightRail onNavigate={onNavigate} />
      </div>
    </div>
  )
}
