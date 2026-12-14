import { STREAM_BASE, streamHeaders } from '../config'

const ADMIN_SESSION_KEY = 'poolseye-admin-session'

export const ACCEPTED_VIDEO_TYPES = '.mp4,.mov,.avi,.mkv,.webm,.m4v,video/*'

// Default chunk size: 1 MB. Small enough to retry cheaply on a flaky tunnel,
// large enough to keep throughput high. Chunks are sent sequentially so the
// stream server can reassemble them in order without buffering the whole file.
const DEFAULT_CHUNK_SIZE = 1024 * 1024

function adminToken() {
  try {
    return JSON.parse(localStorage.getItem(ADMIN_SESSION_KEY) || '{}')?.token || null
  } catch {
    return null
  }
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

/**
 * Upload one chunk to the stream server.
 * Throws on network errors (retryable) or returns the parsed JSON body.
 * Sets err.retryable = true for 5xx / 429 so the caller can back off.
 */
async function uploadChunk({ url, chunk, chunkNo, totalChunks, totalSize, fileName, uploadId, token, signal }) {
  const headers = {
    ...streamHeaders,
    'Content-Type': 'application/octet-stream',
    'X-Upload-Id': uploadId,
    'X-Chunk-Index': String(chunkNo),
    'X-Chunk-Total': String(totalChunks),
    'X-Total-Size': String(totalSize),
    'X-Filename': fileName,
  }
  if (token) headers.Authorization = `Bearer ${token}`

  const res = await fetch(url, {
    method: 'POST',
    headers,
    body: chunk,
    signal,
  })

  if (!res.ok) {
    const err = new Error(`Chunk upload failed (${res.status})`)
    err.status = res.status
    // 5xx / 429 are transient; 4xx (bad file, auth) are not worth retrying.
    err.retryable = res.status >= 500 || res.status === 429
    throw err
  }
  return res.json().catch(() => ({}))
}

/**
 * Upload a whole video in one request (legacy fallback for servers that do not
 * support chunked upload).
 */
function uploadWhole(file, onProgress, signal) {
  return new Promise((resolve) => {
    const xhr = new XMLHttpRequest()
    xhr.open('POST', `${STREAM_BASE}/upload`)
    xhr.setRequestHeader('ngrok-skip-browser-warning', 'true')
    const token = adminToken()
    if (token) xhr.setRequestHeader('Authorization', `Bearer ${token}`)

    xhr.upload.onprogress = (e) => {
      if (signal?.aborted) { xhr.abort(); return }
      if (e.lengthComputable && onProgress) onProgress(Math.round((e.loaded / e.total) * 100))
    }

    xhr.onload = () => {
      if (signal?.aborted) { resolve({ ok: false, error: 'Canceled', aborted: true }); return }
      let data = {}
      try { data = JSON.parse(xhr.responseText || '{}') } catch {}
      if (xhr.status >= 200 && xhr.status < 300) resolve({ ok: true, ...data })
      else resolve({ ok: false, error: data.error || `Upload failed (${xhr.status})`, status: xhr.status })
    }
    xhr.onerror = () => {
      if (signal?.aborted) { resolve({ ok: false, error: 'Canceled', aborted: true }); return }
      resolve({ ok: false, error: 'Cannot reach the stream server. Is live_server.py running?' })
    }
    signal?.addEventListener('abort', () => xhr.abort(), { once: true })

    const form = new FormData()
    form.append('video', file)
    xhr.send(form)
  })
}

/**
 * Upload a video to the stream server so AI detection runs on it.
 *
 * @param {File} file            The video file.
 * @param {(percent: number) => void} onProgress  Progress callback (0-100).
 * @param {object} [options]
 * @param {AbortSignal} [options.signal]   Abort the upload (cancels + stops retries).
 * @param {number} [options.chunkSize=1MB] Chunk size in bytes.
 * @param {number} [options.maxRetries=3]  Retries per chunk on transient failure.
 * @returns {Promise<{ok: boolean, video_name?: string, source?: string, error?: string, aborted?: boolean}>}
 */
export async function uploadVideo(file, onProgress, options = {}) {
  const {
    signal,
    chunkSize = DEFAULT_CHUNK_SIZE,
    maxRetries = 3,
    baseRetryDelayMs = 800,
  } = options

  const token = adminToken()
  const totalSize = file.size
  const totalChunks = Math.max(1, Math.ceil(totalSize / chunkSize))
  const uploadId = typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
    ? crypto.randomUUID()
    : `up-${Date.now()}-${Math.random().toString(36).slice(2)}`

  if (signal?.aborted) {
    return Promise.resolve({ ok: false, error: 'Canceled', aborted: true })
  }

  let uploadedBytes = 0
  const report = (percent) => { if (onProgress) onProgress(Math.min(100, Math.max(0, percent))) }

  const uploadOneChunk = async (chunkNo) => {
    const start = chunkNo * chunkSize
    const end = Math.min(start + chunkSize, totalSize)
    const chunk = file.slice(start, end)
    let lastErr
    for (let attempt = 0; ; attempt++) {
      if (signal?.aborted) {
        return { ok: false, error: 'Canceled', aborted: true }
      }
      try {
        const data = await uploadChunk({
          url: `${STREAM_BASE}/upload`,
          chunk,
          chunkNo,
          totalChunks,
          totalSize,
          fileName: file.name,
          uploadId,
          token,
          signal,
        })
        uploadedBytes += chunk.size
        report((uploadedBytes / totalSize) * 100)
        return { ok: true, ...data }
      } catch (err) {
        lastErr = err
        if (signal?.aborted) {
          return { ok: false, error: 'Canceled', aborted: true }
        }
        const isNetworkError = err instanceof TypeError // fetch failed (DNS, tunnel, offline)
        const explicitRetryable = err.retryable === true
        const shouldRetry = attempt < maxRetries && (isNetworkError || explicitRetryable)
        if (!shouldRetry) break
        await sleep(baseRetryDelayMs * Math.pow(2, attempt))
      }
    }
    return { ok: false, error: lastErr?.message || 'Chunk upload failed', aborted: signal?.aborted }
  }

  // Sequential chunks keep memory bounded and preserve order on the server.
  // Chunks are 0-based to match the server's reassembly logic.
  let finalResult = { ok: true }
  for (let chunkNo = 0; chunkNo < totalChunks; chunkNo++) {
    const result = await uploadOneChunk(chunkNo)
    if (!result.ok) return result
    finalResult = result
  }
  report(100)
  return finalResult
}


/** Switch the stream server back to the live CCTV feed. */
export async function returnToLiveFeed() {
  const token = adminToken()
  try {
    const res = await fetch(`${STREAM_BASE}/source/live`, {
      method: 'POST',
      headers: { ...streamHeaders, ...(token ? { Authorization: `Bearer ${token}` } : {}) },
    })
    const data = await res.json().catch(() => ({}))
    if (!res.ok) return { ok: false, error: data.error || `Request failed (${res.status})` }
    return { ok: true, ...data }
  } catch {
    return { ok: false, error: 'Cannot reach the stream server.' }
  }
}
