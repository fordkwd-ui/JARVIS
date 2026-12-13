import { useEffect, useState, type FormEvent } from "react";
import { KeyRound, Mic, Settings, ShieldCheck, Volume2 } from "lucide-react";
import { ApiError, jarvisApi } from "@/lib/api";
import { Badge, Button, Panel, PanelHeader } from "@/components/ui/Primitives";
import { useJarvisStore } from "@/store/useJarvisStore";
import type { AudioDevicesResponse } from "@/types/jarvis";

export function SettingsPanel() {
  const {
    voiceStatus,
    securityPosture,
    detailedHealth,
    session,
    setApiToken,
    refreshCore,
  } = useJarvisStore();

  const [devices, setDevices] = useState<AudioDevicesResponse | null>(null);
  const [selectedIn, setSelectedIn] = useState("");
  const [selectedOut, setSelectedOut] = useState("");
  const [wakeThreshold, setWakeThreshold] = useState(0.5);
  const [vadThreshold, setVadThreshold] = useState(0.45);
  const [micGain, setMicGain] = useState(1.0);
  const [bargeIn, setBargeIn] = useState(true);
  const [sessionTokenInput, setSessionTokenInput] = useState("");
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    void (async () => {
      try {
        const dev = await jarvisApi.getAudioDevices();
        setDevices(dev);
        setSelectedIn(dev.selected_input_device || "");
        setSelectedOut(dev.selected_output_device || "");
      } catch {
        // Audio device enumeration may be unavailable in headless mode.
      }
    })();
  }, []);

  useEffect(() => {
    if (voiceStatus) {
      setWakeThreshold(voiceStatus.wake_threshold);
      setVadThreshold(voiceStatus.vad_threshold);
      setMicGain(voiceStatus.mic_gain);
      setBargeIn(voiceStatus.barge_in_enabled);
    }
  }, [voiceStatus]);

  const handleSaveDevices = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    setMessage(null);
    try {
      const updated = await jarvisApi.selectAudioDevices(selectedIn || null, selectedOut || null);
      setDevices(updated);
      setMessage("Updated host audio input/output devices.");
      await refreshCore();
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Failed to update audio devices.");
    }
  };

  const handleSaveSensitivity = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    setMessage(null);
    try {
      await jarvisApi.updateVoiceSensitivity({
        wake_threshold: wakeThreshold,
        vad_threshold: vadThreshold,
        mic_gain: micGain,
        barge_in_enabled: bargeIn,
      });
      setMessage("Updated voice sensitivity & VAD thresholds.");
      await refreshCore();
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Failed to save sensitivity.");
    }
  };

  const handleCalibrate = async () => {
    setError(null);
    setMessage(null);
    try {
      const res = await jarvisApi.calibrateNoise(1.2);
      setMessage(`Noise calibration complete. Ambient RMS floor: ${res.noise_floor_rms.toFixed(5)}`);
      await refreshCore();
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Calibration unavailable on headless host.");
    }
  };

  const handleApplyBearerToken = async (e: FormEvent) => {
    e.preventDefault();
    await setApiToken(sessionTokenInput);
    setSessionTokenInput("");
    setMessage("Updated session Bearer token in browser sessionStorage.");
  };

  return (
    <div className="space-y-5">
      {message && (
        <div className="rounded-lg border border-cyan-500/35 bg-cyan-950/30 px-4 py-2.5 text-xs text-cyan-200">
          {message}
        </div>
      )}
      {error && (
        <div className="rounded-lg border border-rose-500/40 bg-rose-950/35 px-4 py-2.5 text-xs text-rose-200">
          {error}
        </div>
      )}

      <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
        {/* Audio Devices & Sensitivity */}
        <Panel className="lg:col-span-6">
          <PanelHeader
            title="Audio Hardware & Voice Calibration"
            subtitle="Configure host microphone, TTS output, wake/VAD sensitivity & noise floor"
            icon={<Mic className="h-4 w-4" />}
            action={
              <Button size="sm" variant="secondary" onClick={() => void handleCalibrate()}>
                <Volume2 className="h-3.5 w-3.5" /> Calibrate Noise
              </Button>
            }
          />
          <div className="space-y-5 p-5">
            <form onSubmit={handleSaveDevices} className="space-y-3">
              <div>
                <label className="mb-1 block text-xs text-slate-400">Input Device (Microphone)</label>
                <select
                  value={selectedIn}
                  onChange={(e) => setSelectedIn(e.target.value)}
                  className="w-full rounded-lg border border-slate-700 bg-[#070b12] px-3 py-2 text-xs text-slate-100"
                >
                  <option value="">System Default Input</option>
                  {(devices?.input_devices ?? []).map((d) => (
                    <option key={`${d.index}-${d.name}`} value={d.name}>
                      {d.name} ({d.hostapi})
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label className="mb-1 block text-xs text-slate-400">Output Device / Speaker</label>
                <select
                  value={selectedOut}
                  onChange={(e) => setSelectedOut(e.target.value)}
                  className="w-full rounded-lg border border-slate-700 bg-[#070b12] px-3 py-2 text-xs text-slate-100"
                >
                  <option value="">System Default Output</option>
                  {(devices?.output_devices ?? []).map((d) => (
                    <option key={`${d.index}-${d.name}`} value={d.name}>
                      {d.name} ({d.hostapi})
                    </option>
                  ))}
                </select>
              </div>
              <Button type="submit" size="sm" variant="secondary">
                Save Audio Devices
              </Button>
            </form>

            <form
              onSubmit={handleSaveSensitivity}
              className="space-y-3 border-t border-slate-800 pt-4 text-xs"
            >
              <div>
                <div className="flex justify-between text-slate-300">
                  <span>Wake Threshold</span>
                  <span className="font-mono text-cyan-300">{wakeThreshold.toFixed(2)}</span>
                </div>
                <input
                  type="range"
                  min={0.1}
                  max={0.95}
                  step={0.05}
                  value={wakeThreshold}
                  onChange={(e) => setWakeThreshold(Number(e.target.value))}
                  className="w-full accent-cyan-400"
                />
              </div>

              <div>
                <div className="flex justify-between text-slate-300">
                  <span>VAD Threshold</span>
                  <span className="font-mono text-cyan-300">{vadThreshold.toFixed(2)}</span>
                </div>
                <input
                  type="range"
                  min={0.1}
                  max={0.95}
                  step={0.05}
                  value={vadThreshold}
                  onChange={(e) => setVadThreshold(Number(e.target.value))}
                  className="w-full accent-cyan-400"
                />
              </div>

              <div>
                <div className="flex justify-between text-slate-300">
                  <span>Microphone Gain</span>
                  <span className="font-mono text-cyan-300">{micGain.toFixed(2)}x</span>
                </div>
                <input
                  type="range"
                  min={0.3}
                  max={3.0}
                  step={0.1}
                  value={micGain}
                  onChange={(e) => setMicGain(Number(e.target.value))}
                  className="w-full accent-cyan-400"
                />
              </div>

              <label className="flex items-center gap-2 text-slate-300">
                <input
                  type="checkbox"
                  checked={bargeIn}
                  onChange={(e) => setBargeIn(e.target.checked)}
                  className="accent-cyan-400"
                />
                Enable Barge-In Interruption During Speech
              </label>

              <Button type="submit" size="sm" variant="primary">
                <Settings className="h-3.5 w-3.5" /> Save Sensitivity
              </Button>
            </form>
          </div>
        </Panel>

        {/* Security Posture & Remote Channels */}
        <Panel className="lg:col-span-6">
          <PanelHeader
            title="Security Posture & Remote Access"
            subtitle="Authenticated session, Tailscale Serve & Telegram runtime state"
            icon={<ShieldCheck className="h-4 w-4" />}
          />
          <div className="space-y-4 p-5 text-xs">
            <div className="grid grid-cols-2 gap-2.5">
              <div className="rounded-lg border border-slate-800 bg-[#070b12] p-3">
                <div className="text-slate-400">Standard User Exec</div>
                <Badge
                  variant={securityPosture?.standard_user_execution ? "emerald" : "rose"}
                  className="mt-1"
                >
                  {securityPosture?.standard_user_execution ? "SAFE (STANDARD)" : "PRIVILEGED"}
                </Badge>
              </div>
              <div className="rounded-lg border border-slate-800 bg-[#070b12] p-3">
                <div className="text-slate-400">Loopback Isolation</div>
                <Badge
                  variant={securityPosture?.localhost_bound ? "emerald" : "amber"}
                  className="mt-1"
                >
                  {securityPosture?.localhost_bound ? "127.0.0.1 BOUND" : "CHECK BINDING"}
                </Badge>
              </div>
              <div className="rounded-lg border border-slate-800 bg-[#070b12] p-3">
                <div className="text-slate-400">Telegram Bot</div>
                <Badge
                  variant={
                    (detailedHealth?.checks.telegram.enabled as boolean) ? "cyan" : "slate"
                  }
                  className="mt-1"
                >
                  {String(detailedHealth?.checks.telegram.state || (detailedHealth?.checks.telegram.enabled ? "ENABLED" : "DISABLED"))}
                </Badge>
              </div>
              <div className="rounded-lg border border-slate-800 bg-[#070b12] p-3">
                <div className="text-slate-400">Tailscale Serve</div>
                <Badge
                  variant={
                    (detailedHealth?.checks.tailscale.enabled as boolean) ? "cyan" : "slate"
                  }
                  className="mt-1"
                >
                  {detailedHealth?.checks.tailscale.enabled ? "PRIVATE SERVE" : "DISABLED"}
                </Badge>
              </div>
            </div>

            <form
              onSubmit={handleApplyBearerToken}
              className="space-y-2 border-t border-slate-800 pt-4"
            >
              <label className="flex items-center gap-1.5 font-medium text-slate-300">
                <KeyRound className="h-3.5 w-3.5 text-cyan-400" />
                Session Bearer Token Override (Session-Only)
              </label>
              <div className="flex gap-2">
                <input
                  type="password"
                  value={sessionTokenInput}
                  onChange={(e) => setSessionTokenInput(e.target.value)}
                  placeholder="Optional token for WebSocket/Bearer calls..."
                  className="flex-1 rounded-lg border border-slate-700 bg-[#070b12] px-3 py-2 font-mono text-xs"
                />
                <Button type="submit" size="sm" variant="secondary">
                  Apply
                </Button>
              </div>
              <p className="text-[11px] text-slate-500">
                Current Session: {session?.authenticated ? "Authenticated" : "Localhost Loopback"} • Rate limit:{" "}
                {securityPosture?.api_rate_limit.max_requests ?? "—"}/
                {securityPosture?.api_rate_limit.window_seconds ?? "—"}s
              </p>
            </form>
          </div>
        </Panel>
      </div>
    </div>
  );
}
