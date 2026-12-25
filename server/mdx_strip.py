#!/usr/bin/env python3
"""MDX-Net ONNX vocal stripper.

Model profiles by filename:
- UVR-MDX-NET-Inst_HQ_3 (default): predicts the INSTRUMENTAL directly
  (n_fft 6144, dim_f 3072, compensate 1.022). Cleanest backing track:
  lead AND backing vocals are removed.
- UVR_MDXNET_KARA: predicts lead vocals to subtract (n_fft 4096,
  dim_f 2048, compensate 1.05) but is trained to KEEP backing vocals
  in the instrumental -- user heard lyrics still audible with it
  (2026-12-25), so it is only a fallback now.
Env MDX_NFFT/MDX_DIMF/DISCOTECA_STRIP_COMPENSATE/DISCOTECA_STRIP_DIRECT
override the profile.
"""
import os, sys, time, subprocess
import numpy as np
import onnxruntime as ort

def _env_int(name, default, lo, hi):
    try:
        return max(lo, min(hi, int(os.environ.get(name) or default)))
    except Exception:
        return default

def _env_float(name, default, lo, hi):
    try:
        v = float(os.environ.get(name) or default)
    except Exception:
        return default
    # nan/inf/absurd compensate used to produce garbage audio that still
    # passed valid_audio and got cached; Rust stripper validates likewise.
    return v if lo < v < hi else default

N_FFT = 4096
HOP = 1024
DIM_F = 2048
DIM_T = 256
DIRECT = False          # model predicts instrumental (not vocals)
COMPENSATE = 1.05

def _profile(model_path):
    """Set globals from the model filename; env overrides win."""
    global N_FFT, DIM_F, DIRECT, COMPENSATE
    name = os.path.basename(model_path or "").lower()
    if "inst_hq_3" in name or "inst-hq-3" in name:
        N_FFT, DIM_F, DIRECT, COMPENSATE = 6144, 3072, True, 1.022
    elif "9662" in name:
        # All-vocals model at KARA-like speed (dim_f 2048): lead AND
        # backing vocals removed, unlike KARA which keeps backing.
        N_FFT, DIM_F, DIRECT, COMPENSATE = 6144, 2048, False, 1.035
    elif "kara" in name:
        N_FFT, DIM_F, DIRECT, COMPENSATE = 4096, 2048, False, 1.05
    N_FFT = _env_int("MDX_NFFT", N_FFT, 512, 16384)
    DIM_F = _env_int("MDX_DIMF", DIM_F, 16, N_FFT // 2 + 1)
    if os.environ.get("DISCOTECA_STRIP_DIRECT") in ("0", "1"):
        DIRECT = os.environ["DISCOTECA_STRIP_DIRECT"] == "1"
    COMPENSATE = _env_float("DISCOTECA_STRIP_COMPENSATE", COMPENSATE, 0.5, 1.5)
    print("model profile n_fft=%d dim_f=%d direct=%s compensate=%.3f"
          % (N_FFT, DIM_F, DIRECT, COMPENSATE), flush=True)

def load_wav(path):
    raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", path,
                                   "-f", "f32le", "-ac", "2", "-ar", "44100", "-"])
    audio = np.frombuffer(raw, dtype=np.float32).reshape(-1, 2).T.copy()  # 2 x N
    # Crafted f32 WAVs can carry NaN/Inf; one NaN poisons the whole
    # spectrogram and the cached instrumental. Silence those samples.
    np.nan_to_num(audio, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
    return audio

def stft(x):
    win = np.hanning(N_FFT).astype(np.float32)
    pad = N_FFT // 2
    xp = np.pad(x, ((0, 0), (pad, pad)), mode="reflect")
    frames = 1 + (xp.shape[1] - N_FFT) // HOP
    out = np.empty((2, N_FFT // 2 + 1, frames), dtype=np.complex64)
    # Strided view, not a frames x N_FFT int64 index matrix (254MB / 3min).
    from numpy.lib.stride_tricks import sliding_window_view
    for ch in range(2):
        view = sliding_window_view(xp[ch], N_FFT)[::HOP][:frames]
        out[ch] = np.fft.rfft(view * win, axis=1).T
    return out

def istft(spec, length):
    win = np.hanning(N_FFT).astype(np.float32)
    frames = spec.shape[2]
    total = N_FFT + HOP * (frames - 1)
    out = np.zeros((2, total), dtype=np.float32)
    norm = np.zeros(total, dtype=np.float32)
    if N_FFT % HOP == 0:
        # Overlap-add as N_FFT/HOP shifted block adds instead of one
        # Python slice-add per frame (~7700 for 3min). Same maths;
        # addition order differs, max diff ~1e-7 on synthetic audio.
        k = N_FFT // HOP
        ws = (win * win).reshape(k, HOP)
        for j in range(k):
            norm[j * HOP:j * HOP + frames * HOP].reshape(frames, HOP)[:] += ws[j]
        for ch in range(2):
            buf = np.fft.irfft(spec[ch].T, n=N_FFT, axis=1).astype(np.float32) * win
            blocks = buf.reshape(frames, k, HOP)
            for j in range(k):
                out[ch, j * HOP:j * HOP + frames * HOP].reshape(frames, HOP)[:] \
                    += blocks[:, j]
    else:
        for ch in range(2):
            buf = np.fft.irfft(spec[ch].T, n=N_FFT, axis=1).astype(np.float32) * win
            for i in range(frames):
                out[ch, i * HOP:i * HOP + N_FFT] += buf[i]
        for i in range(frames):
            norm[i * HOP:i * HOP + N_FFT] += win * win
    out /= np.maximum(norm, 1e-8)
    pad = N_FFT // 2
    return out[:, pad:pad + length]

def main(inp, model, outp):
    _profile(model)
    t0 = time.time(); audio = load_wav(inp); length = audio.shape[1]
    if length == 0:
        raise SystemExit("no audio decoded")
    spec = stft(audio)
    print("load+stft", round(time.time() - t0, 2), spec.shape, flush=True)
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = _env_int("DISCOTECA_STRIP_THREADS", 4, 1, 16)
    opts.inter_op_num_threads = 1
    opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    # Measured on the Chromebook (30s clip): arena+mem-pattern off cut
    # peak RSS 1328MB -> 1098MB and time 39s -> 32s. The arena preallocates
    # every intermediate; on a ~1GB-available machine that is the strip.
    opts.enable_cpu_mem_arena = False
    opts.enable_mem_pattern = False
    providers = ["CPUExecutionProvider"]
    if os.environ.get("DISCOTECA_STRIP_OPENVINO") == "1" \
            and "OpenVINOExecutionProvider" in ort.get_available_providers():
        # Opt-in A/B only (needs the onnxruntime-openvino package; not in
        # requirements.txt). Inference is >97% of strip time, so a faster
        # EP is the only big lever left, but OpenVINO compile time can
        # eat the gain: cache_dir persists the compiled model between
        # songs. Any failure falls back to the plain CPU session below,
        # never to Demucs. Default off: current path is unchanged.
        import tempfile
        cache = os.environ.get("DISCOTECA_STRIP_OV_CACHE") or os.path.join(
            tempfile.gettempdir(), "discoteca-ov-cache")
        try:
            os.makedirs(cache, exist_ok=True)
        except OSError:
            cache = ""
        providers = [("OpenVINOExecutionProvider",
                      {"device_type": "CPU", "precision": "FP32",
                       **({"cache_dir": cache} if cache else {})}),
                     "CPUExecutionProvider"]
    try:
        sess = ort.InferenceSession(model, sess_options=opts,
                                    providers=providers)
    except Exception as e:
        if providers == ["CPUExecutionProvider"]:
            raise
        print("OpenVINO session failed (%s); using CPU EP" % e, flush=True)
        sess = ort.InferenceSession(model, sess_options=opts,
                                    providers=["CPUExecutionProvider"])
    print("providers", sess.get_providers(), flush=True)
    input_name = sess.get_inputs()[0].name
    T = spec.shape[2]; result = np.zeros_like(spec)
    weight = np.zeros(T, dtype=np.float32)
    max_gap = _env_int("DISCOTECA_STRIP_STEP",
                       _env_int("MDX_STEP", 248, 64, DIM_T), 64, DIM_T)
    if T <= DIM_T:
        starts = [0]
    else:
        span = T - DIM_T; chunks = (span + max_gap - 1) // max_gap + 1
        starts = [i * span // (chunks - 1) for i in range(chunks)]
    w = np.hanning(DIM_T).astype(np.float32) + 0.1
    # Preallocated in/out buffers: np.stack(...).astype() copied the
    # 8MB chunk twice per inference, and est*w allocated another.
    x = np.empty((1, 4, DIM_F, DIM_T), dtype=np.float32)
    est = np.empty((2, DIM_F, DIM_T), dtype=np.complex64)
    t1 = time.time()
    for si, s in enumerate(starts):
        n = min(DIM_T, T - s)
        chunk = spec[:, :DIM_F, s:s + n]
        x[0, 0, :, :n] = chunk[0].real
        x[0, 1, :, :n] = chunk[0].imag
        x[0, 2, :, :n] = chunk[1].real
        x[0, 3, :, :n] = chunk[1].imag
        if n < DIM_T:
            x[:, :, :, n:] = 0  # reused buffer: no stale tail leak
        y = sess.run(None, {input_name: x})[0][0]
        est[0].real = y[0]; est[0].imag = y[1]
        est[1].real = y[2]; est[1].imag = y[3]
        if DIRECT:
            est[:, :3] = chunk[:, :3]  # keep original sub-bass/kick
        else:
            est[:, :3] = 0  # predicted sub-bass must not cancel kick/bass
        est *= w
        result[:, :DIM_F, s:s + n] += est[:, :, :n]
        weight[s:s + n] += w[:n]
        print(si + 1, "/", len(starts), round(time.time() - t1, 1), flush=True)
    del spec, sess
    result[:, :DIM_F] /= np.maximum(weight, 1e-8)
    result[:, DIM_F:] = 0
    pred = istft(result, length); del result
    pred *= COMPENSATE
    if DIRECT:
        wav = pred  # model already predicted the instrumental
    else:
        audio -= pred; del pred
        wav = audio
    np.nan_to_num(wav, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
    peak = float(np.max(np.abs(wav))) if wav.size else 0.0
    # Segment strips disable peak-scaling: per-segment gain would make
    # volume jump at every join. Whole-song strips keep it.
    if peak > 0.99 and os.environ.get("DISCOTECA_STRIP_NO_PEAK") != "1":
        wav *= 0.99 / peak  # peak-scale, never hard-clip
    print("infer+istft", round(time.time() - t1, 2),
          "total", round(time.time() - t0, 2), flush=True)
    p = subprocess.Popen(["ffmpeg", "-y", "-v", "error", "-f", "f32le",
                          "-ac", "2", "-ar", "44100", "-i", "-",
                          "-codec:a", "libmp3lame", "-b:a", "192k", outp],
                         stdin=subprocess.PIPE)
    try:
        # Chunked interleave: wav.T.tobytes() was another full-size copy.
        for i in range(0, length, 44100):
            p.stdin.write(wav[:, i:i + 44100].T.astype(np.float32).tobytes())
        p.stdin.close()
    except BrokenPipeError:
        pass
    if p.wait() != 0:
        raise SystemExit("ffmpeg encode failed rc=%d" % p.returncode)

if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3])
