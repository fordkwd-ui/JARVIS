import { useCallback, useEffect, useRef, useState } from "react";

export interface MicCaptureState {
  active: boolean;
  recordingUtterance: boolean;
  amplitude: number;
  bars: number[];
  error: string | null;
  supported: boolean;
}

const DEFAULT_BARS = new Array<number>(28).fill(0.06);

function downsampleTo16kPcm16(input: Float32Array, inputSampleRate: number): Int16Array {
  const targetRate = 16000;
  if (inputSampleRate <= targetRate) {
    const out = new Int16Array(input.length);
    for (let i = 0; i < input.length; i += 1) {
      const clamped = Math.max(-1, Math.min(1, input[i]));
      out[i] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
    }
    return out;
  }
  const ratio = inputSampleRate / targetRate;
  const outputLength = Math.floor(input.length / ratio);
  const result = new Int16Array(outputLength);
  for (let i = 0; i < outputLength; i += 1) {
    const start = Math.floor(i * ratio);
    const end = Math.min(input.length, Math.floor((i + 1) * ratio));
    let sum = 0;
    let count = 0;
    for (let j = start; j < end; j += 1) {
      sum += input[j];
      count += 1;
    }
    const avg = count > 0 ? sum / count : 0;
    const clamped = Math.max(-1, Math.min(1, avg));
    result[i] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
  }
  return result;
}

function int16ToBase64(pcm: Int16Array): string {
  const bytes = new Uint8Array(pcm.buffer);
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

export function useMicAmplitude() {
  const supported =
    typeof navigator !== "undefined" &&
    Boolean(navigator.mediaDevices && navigator.mediaDevices.getUserMedia);

  const [state, setState] = useState<MicCaptureState>({
    active: false,
    recordingUtterance: false,
    amplitude: 0,
    bars: DEFAULT_BARS,
    error: null,
    supported,
  });

  const streamRef = useRef<MediaStream | null>(null);
  const audioCtxRef = useRef<AudioContext | null>(null);
  const rafRef = useRef<number | null>(null);
  const recorderChunksRef = useRef<Float32Array[]>([]);
  const recordingFlagRef = useRef(false);
  const processorRef = useRef<ScriptProcessorNode | null>(null);

  const stopMonitor = useCallback(() => {
    if (rafRef.current !== null) {
      cancelAnimationFrame(rafRef.current);
      rafRef.current = null;
    }
    if (processorRef.current) {
      processorRef.current.disconnect();
      processorRef.current = null;
    }
    if (streamRef.current) {
      for (const track of streamRef.current.getTracks()) {
        track.stop();
      }
      streamRef.current = null;
    }
    if (audioCtxRef.current) {
      void audioCtxRef.current.close();
      audioCtxRef.current = null;
    }
    recordingFlagRef.current = false;
    setState((s) => ({
      ...s,
      active: false,
      recordingUtterance: false,
      amplitude: 0,
      bars: DEFAULT_BARS,
    }));
  }, []);

  const startMonitor = useCallback(async () => {
    if (!supported) {
      setState((s) => ({ ...s, error: "Browser WebAudio microphone capture is unavailable." }));
      return false;
    }
    if (streamRef.current) return true;

    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      const AudioCtx = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
      const ctx = new AudioCtx();
      const source = ctx.createMediaStreamSource(stream);
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 256;
      analyser.smoothingTimeConstant = 0.75;
      source.connect(analyser);

      // Capture raw PCM samples only when explicitly recording an utterance to send to backend STT.
      const processor = ctx.createScriptProcessor(4096, 1, 1);
      const silentGain = ctx.createGain();
      silentGain.gain.value = 0;
      processor.onaudioprocess = (ev) => {
        if (!recordingFlagRef.current) return;
        const channel = ev.inputBuffer.getChannelData(0);
        recorderChunksRef.current.push(new Float32Array(channel));
      };
      source.connect(processor);
      processor.connect(silentGain);
      silentGain.connect(ctx.destination);

      streamRef.current = stream;
      audioCtxRef.current = ctx;
      processorRef.current = processor;

      const timeData = new Uint8Array(analyser.fftSize);
      const freqData = new Uint8Array(analyser.frequencyBinCount);

      const sampleLoop = () => {
        analyser.getByteTimeDomainData(timeData);
        analyser.getByteFrequencyData(freqData);

        let sumSq = 0;
        for (let i = 0; i < timeData.length; i += 1) {
          const norm = (timeData[i] - 128) / 128;
          sumSq += norm * norm;
        }
        const rms = Math.min(1, Math.sqrt(sumSq / timeData.length) * 3.2);

        const bars: number[] = [];
        const step = Math.max(1, Math.floor(freqData.length / 28));
        for (let i = 0; i < 28; i += 1) {
          const v = freqData[Math.min(freqData.length - 1, i * step)] / 255;
          bars.push(Math.max(0.06, v));
        }

        setState((s) => ({
          ...s,
          active: true,
          error: null,
          amplitude: rms,
          bars,
        }));
        rafRef.current = requestAnimationFrame(sampleLoop);
      };
      rafRef.current = requestAnimationFrame(sampleLoop);
      return true;
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Microphone permission denied.";
      setState((s) => ({ ...s, active: false, error: msg }));
      return false;
    }
  }, [supported]);

  const startUtteranceCapture = useCallback(async () => {
    const ok = await startMonitor();
    if (!ok) return false;
    recorderChunksRef.current = [];
    recordingFlagRef.current = true;
    setState((s) => ({ ...s, recordingUtterance: true, error: null }));
    return true;
  }, [startMonitor]);

  const finishUtteranceCapture = useCallback((): string | null => {
    recordingFlagRef.current = false;
    setState((s) => ({ ...s, recordingUtterance: false }));
    const chunks = recorderChunksRef.current;
    recorderChunksRef.current = [];
    if (!chunks.length || !audioCtxRef.current) return null;

    const totalLen = chunks.reduce((acc, c) => acc + c.length, 0);
    const merged = new Float32Array(totalLen);
    let offset = 0;
    for (const c of chunks) {
      merged.set(c, offset);
      offset += c.length;
    }
    const pcm16 = downsampleTo16kPcm16(merged, audioCtxRef.current.sampleRate);
    return int16ToBase64(pcm16);
  }, []);

  useEffect(() => () => stopMonitor(), [stopMonitor]);

  return {
    ...state,
    startMonitor,
    stopMonitor,
    startUtteranceCapture,
    finishUtteranceCapture,
  };
}
