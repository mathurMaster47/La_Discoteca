#!/usr/bin/env python3
"""MDX-Net ONNX vocal stripper (UVR_MDXNET_KARA: n_fft 4096, dim_f 2048, dim_t 256)."""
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

N_FFT = _env_int("MDX_NFFT", 4096, 512, 16384)
HOP = 1024
DIM_F = _env_int("MDX_DIMF", 2048, 16, N_FFT // 2 + 1)
DIM_T = 256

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
    sess = ort.InferenceSession(model, sess_options=opts,
                                providers=["CPUExecutionProvider"])
    input_name = sess.get_inputs()[0].name
    T = spec.shape[2]; result = np.zeros_like(spec)
    weight = np.zeros(T, dtype=np.float32)
    max_gap = _env_int("DISCOTECA_STRIP_STEP",
                       _env_int("MDX_STEP", 232, 64, DIM_T), 64, DIM_T)
    if T <= DIM_T:
        starts = [0]
    else:
        span = T - DIM_T; chunks = (span + max_gap - 1) // max_gap + 1
        starts = [i * span // (chunks - 1) for i in range(chunks)]
    w = np.hanning(DIM_T).astype(np.float32) + 0.1
    t1 = time.time()
    for si, s in enumerate(starts):
        chunk = spec[:, :DIM_F, s:s + DIM_T]
        if chunk.shape[2] < DIM_T:
            chunk = np.pad(chunk, ((0, 0), (0, 0), (0, DIM_T - chunk.shape[2])))
        x = np.stack([chunk[0].real, chunk[0].imag,
                      chunk[1].real, chunk[1].imag]).astype(np.float32)[None]
        y = sess.run(None, {input_name: x})[0][0]
        est = np.stack([y[0] + 1j * y[1], y[2] + 1j * y[3]]).astype(np.complex64)
        n = min(DIM_T, T - s)
        est[:, :3] = 0  # predicted sub-bass must not cancel kick/bass
        result[:, :DIM_F, s:s + n] += est[:, :, :n] * w[:n]
        weight[s:s + n] += w[:n]
        print(si + 1, "/", len(starts), round(time.time() - t1, 1), flush=True)
    del spec, sess
    result[:, :DIM_F] /= np.maximum(weight, 1e-8)
    result[:, DIM_F:] = 0
    compensate = _env_float("DISCOTECA_STRIP_COMPENSATE", 1.05, 0.5, 1.5)
    # In-place residual: audio - compensate*vocals without two full copies.
    voc = istft(result, length); del result
    voc *= compensate
    audio -= voc; del voc
    wav = audio
    np.nan_to_num(wav, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
    peak = float(np.max(np.abs(wav))) if wav.size else 0.0
    if peak > 0.99:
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
