"""The file analysis: three sequential passes over the decoded PCM, each exact
over the whole file (see dsp). Within a pass, the work of every measurement on
a chunk goes to the worker pool together.

A: block statistics, frame loudness of every signal, waveform index
B: per-bin percentile spectra (mix, and left/right/side for the per-channel
   cut-off), Welch spectrum, clicks, flat tops, goniometer
C: sfb21 variability, whose band depends on the cut-off found in B

ffmpeg's EBU R128 and true-peak pass, the bit-usage count and SoX's bit depth
run concurrently in threads.
"""

import os
import threading
from collections.abc import Callable

import numpy as np

from .. import config, dsp, formats, tools
from ..pcm import filename, read_rows
from ..views import WAVE_BLOCK
from .external import bit_usage, bit_usage_pcm, loudness, pcm_exact_for_bits
from .levels import FULL_SCALE, dynamics, quiet_floor, side_level_db
from .lowpass import HF_BAND_START, HF_N, HF_REF_BAND, SPEC_N, hf_band_top, lowpass
from .report import analysis_result

# progress(stage, fraction): stage is a key of progress.PRIORS. Called from
# the analysis thread and from the SideJobs threads.
Progress = Callable[[str, float], None]


def chunks(mm: np.memmap, step: int):
    """(offset, left, right) of consecutive chunks; right is left for mono."""
    n, stereo = mm.shape[0], mm.shape[1] > 1
    for a in range(0, n, step):
        rows = read_rows(mm, a, min(n, a + step))
        yield a, rows[:, 0], (rows[:, 1] if stereo else rows[:, 0])


class SideJobs:
    """External-tool measurements, run in threads alongside the passes."""

    def __init__(self, path: str, mm: np.memmap, sr: int, meta: dict, progress: Progress) -> None:
        ext = os.path.splitext(path)[1].lower()
        raw = (filename(mm), sr, mm.shape[1])
        jobs = {"loudness": lambda: loudness(path, raw, lambda f: progress("loudness", f))}
        if formats.is_lossless(meta["codecName"]):
            # From the decoded PCM on the cache disk where that is exact; the
            # source otherwise (a second decode from the library disk).
            if pcm_exact_for_bits(meta):
                jobs["bits"] = lambda: bit_usage_pcm(raw[0], meta, lambda f: progress("bits", f))
            else:
                jobs["bits"] = lambda: bit_usage(path, meta, lambda f: progress("bits", f))
        if ext in formats.SOX_BITDEPTH:
            src = raw if pcm_exact_for_bits(meta) else None
            jobs["soxbits"] = lambda: tools.sox_bitdepth(path, lambda f: progress("soxbits", f), src)
        self.out: dict = {}
        for k in jobs:
            progress(k, 0.0)  # counted from the start, before its first report

        def run(k: str, f) -> None:
            try:
                self.out[k] = f()
            finally:
                progress(k, 1.0)

        self.threads = [
            threading.Thread(target=run, args=(k, f), daemon=True, name=f"side-{k}") for k, f in jobs.items()
        ]
        for t in self.threads:
            t.start()

    def join(self) -> dict:
        for t in self.threads:
            t.join(config.TIMEOUT * 20)
        return self.out


def pass_a(mm, sr, progress):
    """Block statistics, frame RMS of every signal, waveform index."""
    n, stereo = mm.shape[0], mm.shape[1] > 1
    names = ("mix", "left", "right", "side") if stereo else ("left",)
    rms = {s: dsp.FrameRMS(SPEC_N, SPEC_N // 2) for s in names}
    rms_hf = dsp.FrameRMS(HF_N, HF_N // 2)
    index = {s: dsp.BlockExtremes(WAVE_BLOCK) for s in names}
    # One square per sample serves the block statistics and every frame loudness.
    taps: dict[str, list[Callable]] = {
        s: [lambda v, _sq, e=index[s]: e.add(v), lambda _v, sq, r=rms[s]: r.feed_squares(sq)] for s in names
    }
    taps[names[0]].append(lambda _v, sq: rms_hf.feed_squares(sq))
    sm = dsp.Summary(sr, n, stereo, taps)
    for a, L32, R32 in chunks(mm, sm.chunk):
        sm.feed_pair(L32, R32, a)
        progress("levels", (a + len(L32)) / n)
    progress("levels", 1.0)
    sm.finish()
    keeps = {s: dsp.loud_mask(rms[s].finish()) for s in names}
    extremes = {s: e.finish() for s, e in index.items()}
    if not stereo:
        keeps, extremes["mix"] = {"mix": keeps["left"]}, extremes["left"]
    return sm, keeps, dsp.loud_mask(rms_hf.finish()), extremes


def _spectra(sm, keeps, stereo):
    """The percentile spectra to measure. Identical channels are one signal,
    and a silent channel has no spectrum."""
    mix_only = not stereo or sm.identical
    if mix_only:
        return dsp.SpectrumPercentiles(SPEC_N, SPEC_N // 2, keeps["mix"], (50, 90))
    heard = [s for s in keeps if s == "mix" or float(sm.pk["b3"][s].max(initial=0)) > 1e-6]
    qs = {s: (50, 90) if s == "mix" else (90,) for s in heard}
    return dsp.StereoPercentiles(SPEC_N, SPEC_N // 2, {s: keeps[s] for s in heard}, qs)


def pass_b(mm, sr, sm, keeps, progress):
    """Per-bin percentiles, Welch spectrum, clicks, flat tops, goniometer."""
    n, stereo = mm.shape[0], mm.shape[1] > 1
    spec = _spectra(sm, keeps, stereo)
    pairs = isinstance(spec, dsp.StereoPercentiles)
    welch = dsp.WelchMean(1 << 16, 1 << 15)
    clicks = dsp.IsolatedClicks(sr)
    flat = (
        [dsp.LevelRuns(sr, sm.peak, True) for _ in range(2 if stereo else 1)]
        if 0 < sm.peak < FULL_SCALE
        else []
    )
    gonio = dsp.Goniometer(160, sm.ms_lim, correlation=False) if stereo else None
    try:
        for a, L32, R32 in chunks(mm, dsp.core.CHUNK):
            mix = (L32 + R32) * np.float32(0.5) if stereo else L32
            work = [
                (spec, spec.pair_tasks(L32, R32) if pairs else spec.tasks(mix, a)),
                (welch, welch.tasks(mix, a)),
                (clicks, clicks.tasks(mix, a)),
                *((f, f.tasks(x, a)) for f, x in zip(flat, (L32, R32), strict=False)),
            ]
            if gonio:
                work.append((gonio, gonio.pair_tasks(L32, R32)))
            results = iter(dsp.core.run_all([t for _, ts in work for t in ts]))
            for consumer, ts in work:
                consumer.commit([next(results) for _ in ts])
            progress("spectra", (a + len(L32)) / n)
        progress("spectra", 1.0)
        out = spec.finish(lambda f: progress("percentiles", f))
    finally:
        spec.close()
    progress("percentiles", 1.0)
    pct = out if pairs else {"mix": out}
    if stereo and sm.identical:
        p90 = out[0][1:]
        pct["left"] = pct["right"] = (p90, out[1])
    flat_res = None
    if flat:
        cs = [f.finish() for f in flat]
        flat_res = (sum(c for c, _ in cs), sorted(t for _, ts in cs for t in ts))
    density = (gonio.density(), sm.correlation()) if gonio else None
    return pct, welch.finish(), clicks.finish(), flat_res, density


def pass_c(mm, sr, keep_hf, top_hz, progress) -> float | None:
    """sfb21 variability: spread of the 16 kHz-to-cut-off band over loud frames."""
    n, stereo = mm.shape[0], mm.shape[1] > 1
    hf = dsp.BandRatioStd(sr, HF_N, HF_N // 2, keep_hf, HF_REF_BAND, (HF_BAND_START, top_hz))
    for a, L32, R32 in chunks(mm, dsp.core.CHUNK):
        hf.feed((L32 + R32) * np.float32(0.5) if stereo else L32, a)
        progress("sfb21", (a + len(L32)) / n)
    progress("sfb21", 1.0)
    return hf.finish()


def measure(path: str, mm: np.memmap, sr: int, progress: Progress) -> dict:
    """Everything the UI shows about a file."""
    meta = tools.ffprobe(path)
    n, stereo = mm.shape[0], mm.shape[1] > 1
    side_jobs = SideJobs(path, mm, sr, meta, progress)

    sm, keeps, keep_hf, index = pass_a(mm, sr, progress)
    pct, welch, clicks, flat, gonio = pass_b(mm, sr, sm, keeps, progress)
    (med_raw, p90_raw), used = pct["mix"]
    lp = lowpass(p90_raw, med_raw, sr)
    top_hz = hf_band_top(lp["cutoff_hz"], lp["nyq"])
    hf_sd = pass_c(mm, sr, keep_hf, top_hz, progress) if top_hz and n >= SPEC_N * 4 else None
    progress("sfb21", 1.0)  # skipped without a cut-off to measure up to

    side_db = side_level_db(sm.total_ss["mix"] / max(1, n), sm.total_ss["side"] / max(1, n))
    analysis = (
        analysis_result(lp, sr, n, hf_sd, side_db, sm.ss["b05"]["mix"], used) if n >= SPEC_N * 4 else None
    )

    per = {"left": None, "right": None, "side": None}
    if stereo:
        for s in ("left", "right", "side"):
            if s in pct:
                per[s] = lowpass(pct[s][0][0], None, sr)["cutoff_hz"]
    else:
        per["left"] = per["right"] = analysis["cutoffHz"] if analysis else None
    left = mm[:, 0]
    right = mm[:, 1] if stereo else left
    dyn = dynamics(left, right, sr, sm, welch=welch, clicks=clicks, flat=flat)
    side = side_jobs.join()
    meta["bitDepthUsed"] = side.get("soxbits")
    meta["duration"] = n / sr
    stats = {
        "loudness": side.get("loudness") or {},
        "dynamics": dyn,
        "quietFloorDb": quiet_floor(None, sr, sm),
        "channelCutoffs": per,
        "bitUsage": side.get("bits"),
    }
    return {
        "meta": meta,
        "analysis": analysis,
        "stats": stats,
        "index": index,
        "gonio": gonio,
    }
