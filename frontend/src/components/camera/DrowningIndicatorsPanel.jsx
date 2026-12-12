import { Icon } from '../ui/Icon'
import './DrowningIndicatorsPanel.css'

const FEATURE_ORDER = [
  'skeletal_orientation',
  'movement_pattern',
  'head_position',
  'spatial_displacement',
]

const FEATURE_META = {
  skeletal_orientation: {
    label: 'Skeletal Orientation',
    icon: Icon.ArrowUp,
    triggeredTag: 'Vertical Tilt',
    normalTag: 'Horizontal',
  },
  movement_pattern: {
    label: 'Movement Pattern',
    icon: Icon.Waves,
    triggeredTag: 'Erratic Motion',
    normalTag: 'Steady',
  },
  head_position: {
    label: 'Head Position',
    icon: Icon.AlertCircle,
    triggeredTag: 'Bobbing / Low',
    normalTag: 'Above Water',
  },
  spatial_displacement: {
    label: 'Spatial Displacement',
    icon: Icon.MapPin,
    triggeredTag: 'Stationary (7s)',
    normalTag: 'Moving',
  },
}

function formatConfidence(conf) {
  if (conf == null || Number.isNaN(Number(conf))) return '—'
  return `${Math.round(Number(conf) * 100)}%`
}

function formatDuration(sec) {
  const value = Math.max(0, Number(sec) || 0)
  return `${value.toFixed(1)}s`
}

export default function DrowningIndicatorsPanel({
  indicators = [],
  holdSec = 5.0,
  peopleCount = 0,
  online = false,
  error = '',
  onRefresh,
}) {
  const activeCount = indicators.length
  const hasAlert = indicators.some(
    (item) =>
      item.status === 'alert' ||
      Boolean(item.persisted_alert) ||
      Math.max(0, Number(item.persistence_sec) || 0) >= Math.max(0.5, Number(item.hold_sec ?? holdSec) || 5.0)
  )
  const clearedCount = indicators.filter(
    (item) =>
      item.cleared && !Boolean(item.persisted_alert) && Math.max(0, Number(item.persistence_sec) || 0) < Math.max(0.5, Number(item.hold_sec ?? holdSec) || 5.0)
  ).length

  return (
    <section
      className={`panel drowning-indicators-panel${hasAlert ? ' is-alert' : clearedCount > 0 ? ' is-cleared' : activeCount > 0 ? ' is-monitoring' : ''}`}
      aria-label="Drowning Indicators"
    >
      <div className="panel-head drowning-indicators-head">
        <div className="drowning-indicators-title">
          <h3>Drowning Indicators</h3>
          <span className={`drowning-pipeline-pill ${online ? 'on' : 'off'}`}>
            {online ? '● YOLOv11-POSE' : '○ OFFLINE'}
          </span>
          {activeCount > 0 ? (
            <span className={`drowning-flagged-pill ${hasAlert ? 'is-alert' : clearedCount > 0 ? 'is-cleared' : 'is-warn'}`}>
              {activeCount} {activeCount === 1 ? 'swimmer' : 'swimmers'}
              {hasAlert ? ' flagged' : clearedCount > 0 ? ' (cleared)' : ' flagged'}
            </span>
          ) : null}
        </div>

        <div className="drowning-indicators-meta">
          <span>{peopleCount} tracked</span>
          <span>7s window</span>
          {onRefresh ? (
            <button
              type="button"
              className="live-event-refresh"
              onClick={onRefresh}
              title="Refresh indicators"
              aria-label="Refresh drowning indicators"
            >
              <Icon.Refresh />
            </button>
          ) : null}
        </div>
      </div>

      {error ? <div className="live-event-error">{error}</div> : null}

      {activeCount === 0 ? (
        <div className="drowning-indicators-empty">
          <div className="drowning-empty-icon">
            <Icon.CheckCircle />
          </div>
          <div className="drowning-empty-copy">
            <strong>No drowning-distress indicators active</strong>
            <p>
              YOLOv11-Pose is evaluating skeletal orientation, limb movement pattern, head bobbing,
              and 7-second spatial displacement
              {online ? ` across ${peopleCount} tracked ${peopleCount === 1 ? 'person' : 'people'}.` : ' once the CCTV stream connects.'}
            </p>
          </div>
        </div>
      ) : (
        <div className="drowning-cards">
          {indicators.map((item) => {
            const targetHold = Math.max(0.5, Number(item.hold_sec ?? holdSec) || 5.0)
            const persisted = Math.max(0, Number(item.persistence_sec) || 0)
            const progressPct = Math.min(100, Math.round((persisted / targetHold) * 100))
            const isCleared = Boolean(item.cleared)
            const isAlert = item.status === 'alert' || persisted >= targetHold
            const features = item.indicators || {}

            return (
              <article
                key={item.tracking_id}
                className={`drowning-card ${isCleared ? 'is-cleared' : isAlert ? 'is-alert' : 'is-monitoring'}`}
              >
                <div className="drowning-card-top">
                  <div className="drowning-card-id-group">
                    <span className="drowning-track-badge">
                      Tracking ID #{item.tracking_id}
                    </span>
                    {item.zone_label ? (
                      <span className="drowning-zone-pill">{item.zone_label}</span>
                    ) : null}
                    <span className={`drowning-status-pill ${isCleared ? 'is-cleared' : isAlert ? 'is-alert' : 'is-monitoring'}`}>
                      {isCleared ? 'Cleared' : isAlert ? 'Drowning Alert' : 'Potential Distress'}
                    </span>
                  </div>

                  <div className="drowning-metrics">
                    <div className="drowning-metric">
                      <span className="drowning-metric-label">Confidence</span>
                      <span className="drowning-metric-value">{formatConfidence(item.confidence)}</span>
                    </div>
                    <div className="drowning-metric">
                      <span className="drowning-metric-label">Persistence</span>
                      <span className="drowning-metric-value">
                        {formatDuration(persisted)}
                        <span className="drowning-metric-sub"> / {formatDuration(targetHold)}</span>
                      </span>
                    </div>
                  </div>
                </div>

                <div
                  className="drowning-persistence-track"
                  role="progressbar"
                  aria-label={`Persistence timer for Tracking ID #${item.tracking_id}`}
                  aria-valuemin={0}
                  aria-valuemax={targetHold}
                  aria-valuenow={Math.min(targetHold, persisted)}
                >
                  <div
                    className={`drowning-persistence-fill ${isCleared ? 'is-cleared' : isAlert ? 'is-alert' : 'is-monitoring'}`}
                    style={{ width: `${progressPct}%` }}
                  />
                </div>

                <div className="drowning-feature-grid">
                  {FEATURE_ORDER.map((key) => {
                    const meta = FEATURE_META[key]
                    const feature = features[key] || {}
                    const triggered = Boolean(feature.triggered)
                    const FeatureIcon = meta.icon
                    const statusTag = triggered
                      ? meta.triggeredTag
                      : feature.status === 'minimal'
                        ? 'Minimal'
                        : feature.status === 'evaluating'
                          ? 'Evaluating'
                          : meta.normalTag

                    return (
                      <div
                        key={key}
                        className={`drowning-feature-tile ${triggered ? 'is-triggered' : isCleared ? 'is-cleared' : 'is-normal'}`}
                      >
                        <div className="drowning-feature-head">
                          <span className="drowning-feature-name">
                            <FeatureIcon />
                            {feature.label || meta.label}
                          </span>
                          <span className={`drowning-feature-pill ${triggered ? 'is-triggered' : isCleared ? 'is-cleared' : 'is-normal'}`}>
                            {statusTag}
                          </span>
                        </div>
                        <div className="drowning-feature-value">
                          {isCleared ? 'No longer detected' : feature.value || 'Evaluating posture & kinematics…'}
                        </div>
                        {feature.detail && !isCleared ? (
                          <div className="drowning-feature-detail">{feature.detail}</div>
                        ) : null}
                      </div>
                    )
                  })}
                </div>
              </article>
            )
          })}
        </div>
      )}
    </section>
  )
}
