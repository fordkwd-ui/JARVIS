import { useRef, useState } from "react";
import { AudioWaveform, Mic, MicOff, Radio, SlidersHorizontal, Square, Volume2, VolumeX } from "lucide-react";
import { jarvisApi, ApiError } from "@/lib/api";
import { useMicAmplitude } from "@/hooks/useMicAmplitude";
import { useJarvisStore } from "@/store/useJarvisStore";
import { Badge, Button, Panel, PanelHeader } from "@/components/ui/Primitives";
import type { VoiceState } from "@/types/jarvis";

interface OrbTheme {
  label: string;
  ring: string;
  core: string;
  badge: "slate" | "cyan" | "emerald" | "amber" | "rose";
  pulseScale: number;
  description: string;
}

const ORB_THEMES: Record<VoiceState, OrbTheme> = {
  STANDBY: {
    label: "Standby",
    ring: "#38bdf8",
    core: "rgba(56, 189, 248, 0.14)",
    badge: "slate",
    pulseScale: 1,
    description: "Wake word armed / awaiting input",
  },
  WAKE_DETECTED: {
    label: "Listening",
    ring: "#22d3ee",
    core: "rgba(34, 211, 238, 0.25)",
    badge: "cyan",
    pulseScale: 1.07,
    description: "Wake phrase detected",
  },
  LISTENING: {
    label: "Listening",
    ring: "#22d3ee",
    core: "rgba(34, 211, 238, 0.28)",
    badge: "cyan",
    pulseScale: 1.08,
    description: "Capturing speech frames",
  },
  TRANSCRIBING: {
    label: "Transcribing",
    ring: "#38bdf8",
    core: "rgba(56, 189, 248, 0.28)",
    badge: "cyan",
    pulseScale: 1.05,
    description: "Faster-Whisper speech-to-text active",
  },
  THINKING: {
    label: "Thinking",
    ring: "#818cf8",
    core: "rgba(129, 140, 248, 0.28)",
    badge: "cyan",
    pulseScale: 1.06,
    description: "Cloud AI reasoning & memory recall",
  },
  EXECUTING: {
    label: "Executing",
    ring: "#f59e0b",
    core: "rgba(245, 158, 11, 0.26)",
    badge: "amber",
    pulseScale: 1.09,
    description: "Executing permission-checked tool/task",
  },
  SPEAKING: {
    label: "Speaking",
    ring: "#10b981",
    core: "rgba(16, 185, 129, 0.28)",
    badge: "emerald",
    pulseScale: 1.07,
    description: "Synthesizing spoken response",
  },
  ERROR: {
    label: "Error",
    ring: "#f43f5e",
    core: "rgba(244, 63, 94, 0.28)",
    badge: "rose",
    pulseScale: 1.03,
    description: "Voice pipeline fault / recovery",
  },
};

export function VoiceOrb() {
  const { voiceStatus, voiceStateDetail, refreshCore, setActiveModule } = useJarvisStore();
  const mic = useMicAmplitude();
  const [busy, setBusy] = useState(false);
  const [continuousMode, setContinuousMode] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [lastVoiceReply, setLastVoiceReply] = useState<{
    transcript: string;
    reply: string;
    language?: string | null;
  } | null>(null);
  const audioPlayerRef = useRef<HTMLAudioElement | null>(null);

  const rawState: VoiceState = voiceStatus?.state ?? "STANDBY";
  const theme = ORB_THEMES[rawState] ?? ORB_THEMES.STANDBY;

  // Use real browser WebAudio RMS amplitude when active; otherwise reflect backend RMS telemetry.
  const backendRms = voiceStatus?.noise_floor_rms ?? 0;
  const effectiveAmp = mic.active
    ? mic.amplitude
    : rawState === "LISTENING" || rawState === "SPEAKING" || rawState === "EXECUTING"
      ? Math.max(0.18, Math.min(0.85, backendRms > 0 ? backendRms * 10 : 0.32))
      : 0.04;

  const orbScale = theme.pulseScale + effectiveAmp * 0.16;

  const runVoiceAction = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setActionError(null);
    try {
      await fn();
      await refreshCore();
    } catch (err) {
      setActionError(err instanceof ApiError ? err.detail : "Voice endpoint unavailable.");
    } finally {
      setBusy(false);
    }
  };

  const stopAudioPlayback = () => {
    if (audioPlayerRef.current) {
      audioPlayerRef.current.pause();
      audioPlayerRef.current = null;
    }
    if (typeof window !== "undefined" && "speechSynthesis" in window) {
      window.speechSynthesis.cancel();
    }
  };

  const playRemoteReplyAudio = (audioBase64?: string | null, audioMime?: string | null, replyText?: string) => {
    stopAudioPlayback();
    if (audioBase64 && typeof Audio !== "undefined") {
      const mime = audioMime || "audio/wav";
      const audio = new Audio(`data:${mime};base64,${audioBase64}`);
      audioPlayerRef.current = audio;
      void audio.play().catch(() => {
        // Autoplay restriction fallback to browser speech synthesis if available
        if (replyText && typeof window !== "undefined" && "speechSynthesis" in window) {
          window.speechSynthesis.speak(new SpeechSynthesisUtterance(replyText));
        }
      });
      return;
    }
    if (replyText && typeof window !== "undefined" && "speechSynthesis" in window) {
      window.speechSynthesis.speak(new SpeechSynthesisUtterance(replyText));
    }
  };

  const handleToggleBrowserUtterance = async () => {
    setActionError(null);
    if (mic.recordingUtterance) {
      setBusy(true);
      try {
        const b64 = mic.finishUtteranceCapture();
        if (b64) {
          const result = await jarvisApi.remoteVoiceTurn(b64, "remote-browser-voice", true);
          setLastVoiceReply({
            transcript: result.transcript,
            reply: result.reply,
            language: result.detected_language,
          });
          playRemoteReplyAudio(result.audio_base64, result.audio_mime, result.reply);
          await refreshCore();
        }
      } catch (err) {
        setActionError(err instanceof ApiError ? err.detail : "Remote voice transcription failed.");
      } finally {
        setBusy(false);
        if (continuousMode) {
          void mic.startUtteranceCapture();
        }
      }
    } else {
      await mic.startUtteranceCapture();
    }
  };

  const bars = mic.active
    ? mic.bars
    : new Array<number>(28).fill(0).map((_, idx) => {
        if (rawState === "STANDBY") return 0.08 + ((idx % 3) * 0.02);
        const centerDist = Math.abs(idx - 13.5) / 14;
        return Math.max(0.1, (1 - centerDist * 0.7) * (0.3 + effectiveAmp * 0.65));
      });

  return (
    <Panel className="flex flex-col justify-between overflow-hidden">
      <PanelHeader
        title="Neural Voice Core"
        subtitle={voiceStateDetail || theme.description}
        icon={<Radio className="h-4 w-4" />}
        action={
          <div className="flex items-center gap-2">
            <Badge variant={theme.badge} data-testid="voice-orb-state">
              <span
                className="h-1.5 w-1.5 rounded-full"
                style={{ backgroundColor: theme.ring }}
              />
              {theme.label}
            </Badge>
            <Button
              size="sm"
              variant="ghost"
              onClick={() => setActiveModule("settings")}
              title="Audio Configuration"
            >
              <SlidersHorizontal className="h-3.5 w-3.5" />
            </Button>
          </div>
        }
      />

      <div className="flex flex-col items-center px-5 py-6">
        {/* Central Animated Concentric Orb */}
        <div
          className="relative flex h-48 w-48 items-center justify-center"
          role="img"
          aria-label={`JARVIS Voice Orb in ${theme.label} state`}
        >
          {/* Outer telemetry halo */}
          <svg
            viewBox="0 0 200 200"
            className="absolute inset-0 h-full w-full transition-transform duration-150"
            style={{ transform: `scale(${orbScale.toFixed(3)})` }}
          >
            <circle
              cx="100"
              cy="100"
              r="88"
              fill="none"
              stroke={theme.ring}
              strokeOpacity="0.22"
              strokeWidth="1"
              strokeDasharray="6 6"
            />
            <circle
              cx="100"
              cy="100"
              r="72"
              fill="none"
              stroke={theme.ring}
              strokeOpacity="0.45"
              strokeWidth="1.5"
            />
            <circle
              cx="100"
              cy="100"
              r={46 + effectiveAmp * 14}
              fill={theme.core}
              stroke={theme.ring}
              strokeWidth="2"
              className="transition-all duration-100"
            />
          </svg>

          <div className="z-10 flex flex-col items-center text-center">
            <AudioWaveform
              className="h-7 w-7 transition-colors duration-200"
              style={{ color: theme.ring }}
            />
            <span className="mt-1.5 font-mono text-xs font-semibold tracking-widest text-slate-100 uppercase">
              {rawState}
            </span>
            <span className="mt-0.5 font-mono text-[10px] text-slate-400 tabular-nums">
              {mic.active
                ? `MIC ${(mic.amplitude * 100).toFixed(0)}%`
                : `FLOOR ${backendRms.toFixed(4)}`}
            </span>
          </div>
        </div>

        {/* Live Acoustic Waveform Bars (driven by WebAudio RMS when active) */}
        <div
          className="mt-3 flex h-10 w-full max-w-xs items-end justify-center gap-1"
          aria-label="Audio waveform visualizer"
        >
          {bars.map((v, i) => (
            <span
              key={i}
              className="w-1.5 rounded-full transition-all duration-75"
              style={{
                height: `${Math.round(Math.max(12, Math.min(100, v * 100)))}%`,
                backgroundColor: theme.ring,
                opacity: mic.active || rawState !== "STANDBY" ? 0.85 : 0.25,
              }}
            />
          ))}
        </div>

        {/* Metadata row */}
        <div className="mt-4 flex flex-wrap items-center justify-center gap-2 text-[11px] text-slate-400">
          <span>
            Wake: <code className="text-slate-200">{voiceStatus?.wake_phrase || "hey_jarvis"}</code>
          </span>
          <span>•</span>
          <span>
            STT: <code className="text-slate-200">{voiceStatus?.stt_backend || "n/a"}</code>
          </span>
          <span>•</span>
          <span>
            TTS: <code className="text-slate-200">{voiceStatus?.tts_backend || "n/a"}</code>
          </span>
        </div>

        {(actionError || mic.error || voiceStatus?.last_error) && (
          <div className="mt-3 w-full rounded-lg border border-rose-500/35 bg-rose-950/35 px-3 py-2 text-xs text-rose-200">
            {actionError || mic.error || voiceStatus?.last_error}
          </div>
        )}

        {lastVoiceReply && (
          <div className="mt-3 w-full rounded-lg border border-cyan-500/25 bg-[#070b12] px-3 py-2 text-xs">
            <div className="text-slate-400">
              Heard{lastVoiceReply.language ? ` (${lastVoiceReply.language})` : ""}:{" "}
              <span className="text-cyan-300">“{lastVoiceReply.transcript}”</span>
            </div>
            <div className="mt-1 text-slate-200">{lastVoiceReply.reply}</div>
          </div>
        )}

        {/* Controls */}
        <div className="mt-5 flex flex-wrap items-center justify-center gap-2">
          <Button
            variant={mic.recordingUtterance ? "danger" : "primary"}
            size="sm"
            onClick={() => void handleToggleBrowserUtterance()}
            disabled={busy || !mic.supported}
            data-testid="remote-voice-turn-btn"
            title="Capture remote MacBook/iPhone/browser mic audio & process via Faster-Whisper without host mic"
          >
            {mic.recordingUtterance ? <Square className="h-3.5 w-3.5" /> : <Mic className="h-3.5 w-3.5" />}
            {mic.recordingUtterance ? "Send Remote Voice" : "Remote Mic PTT"}
          </Button>

          <Button
            variant={continuousMode ? "primary" : "secondary"}
            size="sm"
            onClick={() => setContinuousMode((c) => !c)}
            disabled={!mic.supported}
            title="Automatically re-arm remote microphone after each response"
          >
            <Volume2 className="h-3.5 w-3.5" />
            {continuousMode ? "Continuous: ON" : "Continuous: OFF"}
          </Button>

          <Button
            variant="secondary"
            size="sm"
            onClick={() => (mic.active ? mic.stopMonitor() : void mic.startMonitor())}
            disabled={!mic.supported}
          >
            {mic.active ? <MicOff className="h-3.5 w-3.5" /> : <AudioWaveform className="h-3.5 w-3.5" />}
            {mic.active ? "Mute Visualizer" : "Mic Visualizer"}
          </Button>

          <Button
            variant="secondary"
            size="sm"
            disabled={busy}
            onClick={() =>
              void runVoiceAction(() =>
                voiceStatus?.listening_active ? jarvisApi.stopVoice() : jarvisApi.startVoice()
              )
            }
          >
            {voiceStatus?.listening_active ? "Stop Host Mic" : "Start Host Mic"}
          </Button>

          <Button
            variant="secondary"
            size="sm"
            disabled={busy}
            onClick={() => void runVoiceAction(() => jarvisApi.pushToTalk())}
          >
            Host PTT
          </Button>

          <Button
            variant="ghost"
            size="sm"
            disabled={busy}
            onClick={() => {
              stopAudioPlayback();
              void runVoiceAction(() => jarvisApi.stopSpeaking());
            }}
            title="Interrupt / Stop speech output"
          >
            <VolumeX className="h-3.5 w-3.5" />
          </Button>
        </div>

        <p className="mt-2.5 text-center text-[10px] text-slate-500">
          Remote Voice uses this device&apos;s browser mic via HTTPS/WSS. Use Push-to-Talk on iOS/Safari where continuous background mic is restricted.
        </p>
      </div>
    </Panel>
  );
}
