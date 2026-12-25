// discoteca-strip: MDX-Net ONNX instrumental inference in Rust.
// stdin: interleaved f32le stereo 44.1kHz. stdout: same, vocals removed.
// Usage: discoteca-strip <model.onnx> < in.raw > out.raw
use ort::{session::{builder::GraphOptimizationLevel, Session}, value::Tensor};
use rustfft::{num_complex::Complex, FftPlanner};
use std::io::{Read, Write};

const N_FFT: usize = 4096;
const HOP: usize = 1024;
const DIM_F: usize = 2048;
const DIM_T: usize = 256;
const BINS: usize = N_FFT / 2 + 1;

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let model = std::env::args().nth(1).expect("usage: discoteca-strip <model.onnx>");
    let env_usize = |k: &str, d: usize| std::env::var(k).ok()
        .and_then(|v| v.parse::<usize>().ok()).filter(|&v| v > 0).unwrap_or(d);
    let threads = env_usize("DISCOTECA_STRIP_THREADS", 4).min(16);
    let max_gap = env_usize("DISCOTECA_STRIP_STEP", 248).clamp(64, DIM_T);
    let compensate: f32 = std::env::var("DISCOTECA_STRIP_COMPENSATE").ok()
        .and_then(|v| v.parse().ok()).filter(|v: &f32| *v > 0.5 && *v < 1.5).unwrap_or(1.05);
    let mut raw = Vec::new();
    std::io::stdin().read_to_end(&mut raw)?;
    let n = raw.len() / 8;
    if n == 0 { return Ok(()); }
    let mut audio = vec![vec![0f32; n], vec![0f32; n]];
    for i in 0..n {
        for ch in 0..2 {
            let o = i * 8 + ch * 4;
            let s = f32::from_le_bytes(raw[o..o + 4].try_into().unwrap());
            // NaN/Inf samples would poison the whole spectrogram.
            audio[ch][i] = if s.is_finite() { s } else { 0.0 };
        }
    }
    drop(raw); // 63MB/3min: do not hold it through inference
    let win: Vec<f32> = (0..N_FFT)
        .map(|i| 0.5 - 0.5 * (2.0 * std::f32::consts::PI * i as f32 / (N_FFT - 1) as f32).cos())
        .collect();
    let pad = N_FFT / 2;
    let frames = 1 + n / HOP;
    // spec[ch][bin][frame]
    let mut planner = FftPlanner::<f32>::new();
    let fft = planner.plan_fft_forward(N_FFT);
    let ifft = planner.plan_fft_inverse(N_FFT);
    let mut spec = vec![vec![vec![Complex::new(0f32, 0f32); frames]; BINS]; 2];
    // One reused FFT buffer: was a fresh 32KB Vec collect per frame
    // (~15k allocations per 3min song, both directions).
    let mut buf = vec![Complex::new(0f32, 0f32); N_FFT];
    for ch in 0..2 {
        for f in 0..frames {
            for i in 0..N_FFT {
                let idx = f * HOP + i;
                let s = if idx < pad {
                    audio[ch][(pad - idx).min(n - 1)]
                } else if idx - pad < n {
                    audio[ch][idx - pad]
                } else {
                    // Reflect (n-2, n-3, ...), matching np.pad reflect
                    // in mdx_strip.py; was edge-repeat (n-1, n-2, ...).
                    let k = idx - pad - n;
                    audio[ch][n.saturating_sub(2 + k.min(n.saturating_sub(2)))]
                };
                buf[i] = Complex::new(s * win[i], 0.0);
            }
            fft.process(&mut buf);
            for b in 0..BINS {
                spec[ch][b][f] = buf[b];
            }
        }
    }
    let env = ort::init().build()?;
    let mut session = Session::builder(&env)?
        .with_optimization_level(GraphOptimizationLevel::Level3)?
        // Mem-pattern pre-plans a whole-graph allocation; off measured
        // lower RSS and faster in Python ONNX on the Chromebook. (No
        // arena toggle in ort rc10 builder; server prefers Python MDX
        // with arena off when free RAM is low.)
        .with_memory_pattern(false)?
        .with_parallel_execution(false)?
        .with_intra_threads(threads)?
        .with_inter_threads(1)?
        .commit_from_file(model)?;
    // No full clone: model bins start at zero, only Nyquist bin is kept.
    let mut result = vec![vec![vec![Complex::new(0f32, 0f32); frames]; BINS]; 2];
    for ch in 0..2 {
        for f in 0..frames { result[ch][BINS - 1][f] = spec[ch][BINS - 1][f]; }
    }
    let mut weight = vec![0f32; frames];
    // Evenly spaced starts: no near-duplicate tail chunk, overlap spread
    // evenly. max_gap 248 = min 8-frame overlap; A/B on Chromebook
    // (88s clip) showed output indistinguishable from 232 (-44dB diff,
    // no seam concentration) with ~5% fewer chunks; 256 showed seams.
    let starts: Vec<usize> = if frames <= DIM_T {
        vec![0]
    } else {
        let span = frames - DIM_T;
        let chunks = (span + max_gap - 1) / max_gap + 1;
        (0..chunks).map(|i| i * span / (chunks - 1)).collect()
    };
    let w: Vec<f32> = (0..DIM_T)
        .map(|i| 0.1 + 0.5 - 0.5 * (2.0 * std::f32::consts::PI * i as f32 / (DIM_T - 1) as f32).cos())
        .collect();
    let mut x = vec![0f32; 4*DIM_F*DIM_T];
    for &s in &starts {
        let idx = |c:usize,b:usize,t:usize| (c*DIM_F+b)*DIM_T+t;
        for b in 0..DIM_F {
            for t in 0..DIM_T {
                if s + t < frames {
                    x[idx(0,b,t)] = spec[0][b][s + t].re;
                    x[idx(1,b,t)] = spec[0][b][s + t].im;
                    x[idx(2,b,t)] = spec[1][b][s + t].re;
                    x[idx(3,b,t)] = spec[1][b][s + t].im;
                } else {
                    // Zero-pad a partial tail chunk; x is reused, so stale
                    // values from the previous chunk must not leak in.
                    x[idx(0,b,t)] = 0.0;
                    x[idx(1,b,t)] = 0.0;
                    x[idx(2,b,t)] = 0.0;
                    x[idx(3,b,t)] = 0.0;
                }
            }
        }
        let outputs = session.run(ort::inputs![Tensor::from_array(([1usize,4,DIM_F,DIM_T], x.clone()))?])?;
        let (_shape, y) = outputs[0].try_extract_tensor::<f32>()?;
        if y.len() < 4 * DIM_F * DIM_T {
            return Err(format!("model output too small: {} values", y.len()).into());
        }
        // Skip first 3 bins (~<32Hz): predicted sub-bass must not cancel kick.
        for b in 3..DIM_F {
            for t in 0..DIM_T {
                if s + t < frames {
                    result[0][b][s + t] += Complex::new(y[idx(0,b,t)], y[idx(1,b,t)]) * w[t];
                    result[1][b][s + t] += Complex::new(y[idx(2,b,t)], y[idx(3,b,t)]) * w[t];
                }
            }
        }
        for t in 0..DIM_T {
            if s + t < frames {
                weight[s + t] += w[t];
            }
        }
        eprintln!("chunk {} done", s);
    }
    drop(spec); // spectrogram no longer needed; free before istft buffers
    drop(x);
    drop(session);
    for ch in 0..2 {
        for b in 0..DIM_F {
            for f in 0..frames {
                result[ch][b][f] /= weight[f].max(1e-8);
            }
        }
    }
    let total = N_FFT + HOP * (frames - 1);
    let mut out = vec![vec![0f32; total]; 2];
    let mut norm = vec![0f32; total];
    for f in 0..frames {
        for i in 0..N_FFT {
            norm[f * HOP + i] += win[i] * win[i];
        }
    }
    for ch in 0..2 {
        for f in 0..frames {
            for b in 0..N_FFT {
                buf[b] = if b < BINS {
                    result[ch][b][f]
                } else {
                    result[ch][N_FFT - b][f].conj()
                };
            }
            ifft.process(&mut buf);
            for i in 0..N_FFT {
                out[ch][f * HOP + i] += buf[i].re / N_FFT as f32 * win[i];
            }
        }
    }
    let mut peak = 0f32;
    for ch in 0..2 {
        for i in 0..n {
            let v = audio[ch][i]
                - compensate * out[ch][pad + i] / norm[pad + i].max(1e-8);
            out[ch][pad + i] = if v.is_finite() { v } else { 0.0 };
            peak = peak.max(out[ch][pad + i].abs());
        }
    }
    // Peak-scale instead of hard clipping drum transients.
    let no_peak = std::env::var("DISCOTECA_STRIP_NO_PEAK").map(|v| v == "1").unwrap_or(false);
    let gain = if peak > 0.99 && !no_peak { 0.99 / peak } else { 1.0 };
    // Stream out in 64KB blocks, not a second full-size byte buffer.
    let mut stdout = std::io::BufWriter::new(std::io::stdout());
    let mut bytes = Vec::with_capacity(65536);
    for i in 0..n {
        for ch in 0..2 {
            bytes.extend_from_slice(&(out[ch][pad + i] * gain).to_le_bytes());
        }
        if bytes.len() >= 65536 {
            stdout.write_all(&bytes)?;
            bytes.clear();
        }
    }
    stdout.write_all(&bytes)?;
    stdout.flush()?;
    Ok(())
}
