export type Channel = "mix" | "left" | "right" | "side"
export type Scale = "linear" | "log"

export interface Listing {
  path: string
  dirs: { name: string; mtime: number }[]
  files: { name: string; size: number; mtime: number }[]
}
export interface Root {
  name: string
  total: number | null
  free: number | null
}
export interface SearchHit {
  path: string
  name: string
  dir: string
  isDir: boolean
}

export interface Analysis {
  cutoffHz: number | null
  dropDb: number
  extentHz: number
  nyquistHz: number
  shelf16k: boolean
  sideDb: number
  verdict: string
  level: "ok" | "warn" | "bad"
  refDb: number
  curve: { hz: number[]; db: number[]; median: number[] }
  shelfDropDb: number
  hiresDb: number | null
  hfSd: number | null
  family: string | null
  resampledFrom: number | null
  crtTone: number | null
  loudestAt: number
}

export interface Info {
  path: string
  codec: string | null
  codecName: string | null
  sampleRate: number
  channels: number
  bits: number | null
  bitDepthUsed: string | null
  duration: number
  bitrate: number
  size: number
  encoder: string | null
  artist: string | null
  title: string | null
  album: string | null
  date: string | null
  analysis: Analysis | null
}

export interface Stats {
  loudness: {
    lufs: number | null
    lra: number | null
    truePeakDb: number | null
    samplePeakDb: number | null
    rmsDb: number | null
    dcOffset: number | null
    flatFactor: number | null
    noiseFloorDb: number | null
    effectiveBits: string | null
  }
  dynamics: {
    dr: number
    drPerChannel: number[]
    clipEvents: number
    flatTopEvents: number
    clipTimes: number[]
    correlation: number | null
    correlationSeries?: number[]
    identicalChannels: boolean
    rumbleDb: number | null
    clicksPerMin: number
  } | null
  quietFloorDb: number | null
  channelCutoffs: { left: number | null; right: number | null; side: number | null }
  bitUsage: { bits: number; ones: number[]; unusedLowBits: number } | null
}

export interface ScanRow {
  name: string
  codec?: string
  sampleRate?: number
  bits?: number | null
  duration?: number
  bitrate?: number
  cutoffHz?: number | null
  level?: "ok" | "warn" | "bad"
  family?: string | null
  shelf16k?: boolean
  hfSd?: number | null
  verdict?: string
  dr?: number
  clipEvents?: number
  lufs?: number | null
  truePeakDb?: number | null
  error?: string
}

/** How far an album scan is, measured by the server: the tracks still to
 * analyse, weighted by size, plus the running one's own progress. */
export interface ScanProgress {
  /** The track being analysed, its stage and its own fraction. */
  name: string
  stage: string
  track: number
  /** Overall fraction 0..1. */
  done: number
  elapsed: number
  eta: number | null
}

/** What a view request (spectrogram, waveform) is doing right now. */
export interface ViewProgress {
  stage: string
  done: number
}

export interface StftMeta {
  cols: number
  rows: number
  t0: number
  t1: number
  f0: number
  f1: number
  scale: Scale
  fft: number
  sr: number
  dbFloor: number
  dbCeil: number
  binHz: number
  framesPerCol: number
  duration: number
}

export interface Stft {
  meta: StftMeta
  data: Uint8Array
}

const q = (o: Record<string, string | number>) =>
  Object.entries(o)
    .map(([k, v]) => `${k}=${encodeURIComponent(v)}`)
    .join("&")

/** Fired when the server wants the API key (401); the AuthGate shows the login. */
export const UNAUTHORIZED = "sas:unauthorized"

async function get(url: string, signal?: AbortSignal, headers?: Record<string, string>): Promise<Response> {
  const r = await fetch(url, { signal, headers })
  if (r.status === 401) {
    window.dispatchEvent(new Event(UNAUTHORIZED))
    throw new Error("API key required")
  }
  return r
}

export interface Health {
  status: string
  version?: string
  indexed?: boolean
  auth: boolean
  authenticated: boolean
  /** A two-factor code is part of a browser login. */
  twofa?: boolean
}

async function json<T>(url: string, signal?: AbortSignal): Promise<T> {
  const r = await get(url, signal)
  const body = await r.json()
  if (!r.ok) throw new Error(body.error ?? r.statusText)
  return body as T
}

export interface StageProgress {
  key: string
  label: string
  done: number
}

/** How far the server's analysis of a file is. Every number is measured by
 * the server where the work happens; nothing here is a client-side timer. */
export interface Progress {
  /** Label of the current main stage. */
  stage: string
  stageKey?: string
  /** Overall fraction 0..1, never decreasing; 1 only when the result is ready. */
  done: number
  /** Seconds since the analysis started. */
  elapsed?: number
  /** Seconds left, estimated from the measured rate; null until measurable. */
  eta?: number | null
  stages?: StageProgress[]
}

const sleep = (ms: number, signal?: AbortSignal) =>
  new Promise<void>((res, rej) => {
    const t = setTimeout(res, ms)
    signal?.addEventListener("abort", () => {
      clearTimeout(t)
      rej(new DOMException("aborted", "AbortError"))
    })
  })

/** Follows the analysis of `path` over Server-Sent Events until it is ready.
 * Resolves true when done, false when the stream is unavailable (the caller
 * then polls); rejects with the server's message when the analysis failed. */
function followProgress(path: string, signal: AbortSignal | undefined, onProgress?: (p: Progress) => void) {
  return new Promise<boolean>((resolve, reject) => {
    if (typeof EventSource === "undefined") return resolve(false)
    const es = new EventSource(`/api/progress?${q({ path })}`)
    const close = (fn: () => void) => {
      es.close()
      signal?.removeEventListener("abort", onAbort)
      fn()
    }
    const onAbort = () => close(() => reject(new DOMException("aborted", "AbortError")))
    signal?.addEventListener("abort", onAbort)
    es.addEventListener("progress", e => onProgress?.(JSON.parse((e as MessageEvent).data) as Progress))
    es.addEventListener("done", e => {
      onProgress?.(JSON.parse((e as MessageEvent).data) as Progress)
      close(() => resolve(true))
    })
    es.addEventListener("failed", e =>
      close(() => reject(new Error((JSON.parse((e as MessageEvent).data) as { error: string }).error))),
    )
    // A dropped or refused stream (401, proxy buffering): fall back to polling.
    es.onerror = () => close(() => resolve(false))
  })
}

/** The analysis of a long file runs in the background; the server answers 202
 * with its progress until the result is ready. Progress then streams over
 * Server-Sent Events, with polling as the fallback. */
async function poll<T>(
  url: string,
  path: string,
  signal?: AbortSignal,
  onProgress?: (p: Progress) => void,
): Promise<T> {
  let streamed = false
  for (;;) {
    const r = await get(url, signal)
    const body = await r.json()
    if (r.status === 202) {
      onProgress?.(body as Progress)
      if (!streamed && onProgress) {
        streamed = true
        if (await followProgress(path, signal, onProgress)) continue
      }
      await sleep(1000, signal)
      continue
    }
    if (!r.ok) throw new Error(body.error ?? r.statusText)
    return body as T
  }
}

export const api = {
  health: () => fetch("/api/health").then(r => r.json() as Promise<Health>),
  /** Exchanges the key (and the two-factor code when enrolled) for an
   * HttpOnly session cookie; false when the key or the code is wrong. */
  async login(key: string, code = ""): Promise<boolean> {
    const r = await fetch("/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key, code }),
    })
    if (r.status === 401) return false
    if (!r.ok) throw new Error(((await r.json()) as { error?: string }).error ?? r.statusText)
    return true
  },
  /** The two-factor secret for an authenticator app; shown once. */
  async twofaSetup(): Promise<{ secret: string; uri: string }> {
    const r = await get("/api/twofa/setup")
    if (!r.ok) throw new Error(((await r.json()) as { error?: string }).error ?? r.statusText)
    return (await r.json()) as { secret: string; uri: string }
  },
  /** Activate a freshly enrolled two-factor secret with a code from the app. */
  async twofaVerify(secret: string, code: string): Promise<boolean> {
    const r = await fetch("/api/twofa/verify", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ secret, code }),
    })
    if (r.status === 401) return false
    if (!r.ok) throw new Error(((await r.json()) as { error?: string }).error ?? r.statusText)
    return true
  },
  /** Disarm two-factor; a valid current code is required. */
  async twofaRemove(code: string): Promise<boolean> {
    const r = await fetch("/api/twofa/remove", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code }),
    })
    if (r.status === 401) return false
    if (!r.ok) throw new Error(((await r.json()) as { error?: string }).error ?? r.statusText)
    return true
  },
  async logout() {
    await fetch("/api/logout", { method: "POST" })
    window.dispatchEvent(new Event(UNAUTHORIZED))
  },
  ls: (path: string) => json<Listing>(`/api/ls?${q({ path })}`),
  roots: () => json<{ roots: Root[]; indexed: boolean; entries: number }>("/api/roots"),
  search: (query: string, signal?: AbortSignal) =>
    json<{ ready: boolean; results: SearchHit[] }>(`/api/search?${q({ q: query, limit: 150 })}`, signal),
  info: (path: string, signal?: AbortSignal, onProgress?: (p: Progress) => void) =>
    poll<Info>(`/api/info?${q({ path })}`, path, signal, onProgress),
  stats: (path: string, signal?: AbortSignal, onProgress?: (p: Progress) => void) =>
    poll<Stats>(`/api/stats?${q({ path })}`, path, signal, onProgress),
  /** rid names the request for viewProgress(). It travels as a header, so the
   * same view keeps the same URL and comes from the browser cache. */
  async stft(p: Record<string, string | number>, rid: string, signal?: AbortSignal): Promise<Stft> {
    const r = await get(`/api/stft?${q(p)}`, signal, { "X-View-Id": rid })
    if (!r.ok) throw new Error((await r.json()).error ?? r.statusText)
    const meta = JSON.parse(r.headers.get("X-Meta") ?? "{}") as StftMeta
    return { meta, data: new Uint8Array(await r.arrayBuffer()) }
  },
  async wave(p: Record<string, string | number>, signal?: AbortSignal): Promise<Float32Array> {
    const r = await get(`/api/wave?${q(p)}`, signal)
    if (!r.ok) throw new Error(r.statusText)
    return new Float32Array(await r.arrayBuffer())
  },
  audioUrl: (path: string, transcode = false) => `/api/audio?${q(transcode ? { path, format: "flac" } : { path })}`,
  async gonio(
    p: Record<string, string | number>,
    signal?: AbortSignal,
  ): Promise<{ size: number; correlation: number; data: Uint8Array }> {
    const r = await get(`/api/gonio?${q(p)}`, signal)
    if (!r.ok) throw new Error(r.statusText)
    const meta = JSON.parse(r.headers.get("X-Meta") ?? "{}")
    return { ...meta, data: new Uint8Array(await r.arrayBuffer()) }
  },
  /** Progress of the view request sent with this rid; null when it is not running. */
  async viewProgress(rid: string, signal?: AbortSignal): Promise<ViewProgress | null> {
    const p = await json<Partial<ViewProgress>>(`/api/view-progress?${q({ rid })}`, signal)
    return p.stage == null ? null : (p as ViewProgress)
  },
  /** Streams one row per track as the server finishes it, stored results
   * first; onNames gets every track of the folder, in order, up front. */
  async scan(
    path: string,
    on: { names: (n: string[]) => void; row: (r: ScanRow) => void; progress: (p: ScanProgress) => void },
    signal?: AbortSignal,
  ) {
    const r = await get(`/api/scan?${q({ path, progress: 1 })}`, signal)
    if (!r.ok || !r.body) throw new Error(r.statusText)
    const reader = r.body.getReader(),
      dec = new TextDecoder()
    let buf = ""
    for (;;) {
      const { value, done } = await reader.read()
      if (done) break
      buf += dec.decode(value, { stream: true })
      let i
      while ((i = buf.indexOf("\n")) >= 0) {
        const line = buf.slice(0, i).trim()
        buf = buf.slice(i + 1)
        if (!line) continue
        const o = JSON.parse(line)
        if ("names" in o) on.names(o.names)
        else if ("progress" in o) on.progress(o.progress)
        else on.row(o as ScanRow)
      }
    }
  },
  soxUrl: (p: Record<string, string | number>) => `/api/spectrogram?${q(p)}`,
}
