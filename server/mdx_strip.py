#!/usr/bin/env python3
"""MDX-Net ONNX vocal stripper (UVR_MDXNET_KARA: n_fft 4096, dim_f 2048, dim_t 256)."""
import sys, time, subprocess, pathlib
import numpy as np
import onnxruntime as ort

import os
N_FFT=int(os.environ.get("MDX_NFFT","4096")); HOP=1024; DIM_F=int(os.environ.get("MDX_DIMF","2048")); DIM_T=256

def load_wav(path):
    raw = subprocess.check_output(["ffmpeg","-v","error","-i",path,"-f","f32le","-ac","2","-ar","44100","-"])
    return np.frombuffer(raw, dtype=np.float32).reshape(-1,2).T.copy()  # 2 x N

def stft(x):
    win = np.hanning(N_FFT).astype(np.float32)
    pad = N_FFT//2
    xp = np.pad(x, ((0,0),(pad,pad)), mode="reflect")
    frames = 1 + (xp.shape[1]-N_FFT)//HOP
    out = np.empty((2, N_FFT//2+1, frames), dtype=np.complex64)
    # Strided view, not a frames x N_FFT int64 index matrix (254MB / 3min).
    from numpy.lib.stride_tricks import sliding_window_view
    for ch in range(2):
        view = sliding_window_view(xp[ch], N_FFT)[::HOP][:frames]
        out[ch] = np.fft.rfft(view*win, axis=1).T
    return out

def istft(spec, length):
    win = np.hanning(N_FFT).astype(np.float32)
    frames = spec.shape[2]
    total = N_FFT + HOP*(frames-1)
    out = np.zeros((2,total), dtype=np.float32)
    norm = np.zeros(total, dtype=np.float32)
    for ch in range(2):
        buf = np.fft.irfft(spec[ch].T, n=N_FFT, axis=1).astype(np.float32)*win
        for i in range(frames):
            out[ch, i*HOP:i*HOP+N_FFT] += buf[i]
        # norm once
    for i in range(frames):
        norm[i*HOP:i*HOP+N_FFT] += win*win
    out /= np.maximum(norm, 1e-8)
    pad = N_FFT//2
    return out[:, pad:pad+length]

def main(inp, model, outp):
    t0=time.time(); audio=load_wav(inp); length=audio.shape[1]
    spec=stft(audio)  # 2 x 3841 x T
    print("load+stft", round(time.time()-t0,2), spec.shape, flush=True)
    opts=ort.SessionOptions()
    opts.intra_op_num_threads=int(os.environ.get("DISCOTECA_STRIP_THREADS","4"))
    opts.inter_op_num_threads=1
    opts.execution_mode=ort.ExecutionMode.ORT_SEQUENTIAL
    opts.graph_optimization_level=ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    sess=ort.InferenceSession(model, sess_options=opts, providers=["CPUExecutionProvider"])
    input_name=sess.get_inputs()[0].name
    T=spec.shape[2]; result=np.zeros_like(spec); weight=np.zeros(T,dtype=np.float32)
    max_gap=int(os.environ.get("DISCOTECA_STRIP_STEP", os.environ.get("MDX_STEP","232")))
    max_gap=max(64,min(DIM_T,max_gap))
    if T<=DIM_T:
        starts=[0]
    else:
        span=T-DIM_T; chunks=(span+max_gap-1)//max_gap+1
        starts=[i*span//(chunks-1) for i in range(chunks)]
    t1=time.time()
    for si,s in enumerate(starts):
        chunk=spec[:,:DIM_F,s:s+DIM_T]
        if chunk.shape[2]<DIM_T:
            chunk=np.pad(chunk,((0,0),(0,0),(0,DIM_T-chunk.shape[2])))
        x=np.stack([chunk[0].real,chunk[0].imag,chunk[1].real,chunk[1].imag]).astype(np.float32)[None]
        y=sess.run(None,{input_name:x})[0][0]
        est=np.stack([y[0]+1j*y[1], y[2]+1j*y[3]]).astype(np.complex64)
        w=np.hanning(DIM_T).astype(np.float32)+0.1
        n=min(DIM_T,T-s)
        est[:,:3]=0  # predicted sub-bass must not cancel kick/bass
        result[:,:DIM_F,s:s+n]+=est[:,:,:n]*w[:n]
        weight[s:s+n]+=w[:n]
        print(si+1,"/",len(starts),round(time.time()-t1,1),flush=True)
    result[:,:DIM_F]/=np.maximum(weight,1e-8)
    result[:,DIM_F:]=0
    compensate=float(os.environ.get("DISCOTECA_STRIP_COMPENSATE","1.05"))
    wav=audio-compensate*istft(result,length)  # KARA predicts vocals; residual is instrumental
    peak=float(np.max(np.abs(wav))) if wav.size else 0.0
    if peak>0.99: wav*=0.99/peak  # peak-scale, never hard-clip
    print("infer+istft",round(time.time()-t1,2),"total",round(time.time()-t0,2))
    p=subprocess.Popen(["ffmpeg","-y","-v","error","-f","f32le","-ac","2","-ar","44100","-i","-","-codec:a","libmp3lame","-b:a","192k",outp],stdin=subprocess.PIPE)
    p.communicate(wav.T.astype(np.float32).tobytes())

if __name__=="__main__":
    main(sys.argv[1],sys.argv[2],sys.argv[3])
