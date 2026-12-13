import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "@/App";
import { useJarvisStore } from "@/store/useJarvisStore";

class MockWebSocket {
  static instances: MockWebSocket[] = [];
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;

  url: string;
  readyState = MockWebSocket.OPEN;
  onopen: (() => void) | null = null;
  onmessage: ((ev: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  sent: string[] = [];

  constructor(url: string) {
    this.url = url;
    MockWebSocket.instances.push(this);
    queueMicrotask(() => this.onopen?.());
  }

  send(msg: string) {
    this.sent.push(msg);
  }

  close() {
    this.readyState = MockWebSocket.CLOSED;
    this.onclose?.();
  }

  emitEvent(topic: string, payload: Record<string, unknown>) {
    this.onmessage?.({
      data: JSON.stringify({
        topic,
        source: "test",
        timestamp: new Date().toISOString(),
        payload,
      }),
    });
  }
}

function makeDetailedHealth(voiceState = "STANDBY") {
  return {
    status: "ok",
    app: "JARVIS",
    version: "1.0.0",
    policy: {
      cloud_only_reasoning: true,
      local_llms_allowed: false,
      ollama_allowed: false,
      allow_paid_models: false,
      credential_store_backend: "WindowsCredentialManager",
      sensitive_egress_blocked: true,
      standard_user_execution: true,
      permission_levels_enforced: [1, 2, 3, 4],
    },
    checks: {
      database: { healthy: true },
      cloud_ai_providers: [
        {
          name: "gemini",
          configured: true,
          credential_source: "credential_manager",
          default_model: "gemini-2.5-flash",
          allow_paid_models: false,
          healthy: true,
          consecutive_failures: 0,
          cooldown_until_epoch: null,
          last_error: null,
        },
      ],
      cloud_ai_usage: {
        total_requests: 14,
        total_tokens: 4200,
        prompt_tokens: 2800,
        completion_tokens: 1400,
        breakdown: [
          {
            provider: "gemini",
            model: "gemini-2.5-flash",
            total_requests: 14,
            completed_requests: 14,
            failed_requests: 0,
            rate_limited_requests: 0,
            cancelled_requests: 0,
            prompt_tokens: 2800,
            completion_tokens: 1400,
            total_tokens: 4200,
          },
        ],
      },
      hermes: { mode: "disabled", enabled: false, available: false },
      tools_registered: 24,
      scheduler: { running: true },
      voice: {
        enabled: true,
        listening_active: true,
        state: voiceState,
        wake_phrase: "hey_jarvis",
        wake_model_verified: true,
        wake_model_path: "models/hey_jarvis.onnx",
        vad_backend: "silero_onnx",
        vad_available: true,
        tts_backend: "pyttsx3",
        tts_available: true,
        voices: ["David"],
        stt_backend: "faster_whisper",
        stt_available: true,
        stt_model: "base",
        stt_compute_type: "int8",
        available_stt_engines: ["faster_whisper"],
        language_mode: "auto",
        noise_floor_rms: 0.0123,
        mic_gain: 1.0,
        wake_threshold: 0.5,
        vad_threshold: 0.45,
        followup_seconds: 8,
        barge_in_enabled: true,
        selected_input_device: "Default Mic",
        selected_output_device: "Default Speaker",
        retain_audio: false,
        cloud_stt_enabled: false,
        dropped_audio_frames: 0,
        reconnect_count: 0,
        last_error: null,
      },
      windows_automation: { available: true },
      browser_automation: { enabled: true },
      telegram: { enabled: true, state: "polling" },
      tailscale: { enabled: true },
      websocket_subscribers: 1,
    },
    telemetry: {
      hostname: "JARVIS-WIN-I7",
      platform: "Windows-11",
      python_version: "3.12.10",
      cpu_count_logical: 16,
      cpu_percent: 23.4,
      memory_total_mb: 16384,
      memory_available_mb: 10240,
      memory_percent: 37.5,
      disk_path: "C:\\",
      disk_total_gb: 512,
      disk_free_gb: 280,
      disk_percent: 45.3,
      process_pid: 4242,
      process_rss_mb: 184.2,
      process_uptime_seconds: 7200,
      boot_time_utc: "2026-12-13T10:00:00Z",
      collected_at_utc: "2026-12-13T12:00:00Z",
    },
    timestamp_utc: "2026-12-13T12:00:00Z",
  };
}

describe("JARVIS Production Frontend", () => {
  let authenticated = false;
  let emergencyCalls = 0;
  let decidedApproval: { id: string; approve: boolean } | null = null;
  let remoteSession = false;
  let revokedSessionId: string | null = null;

  beforeEach(() => {
    authenticated = true;
    emergencyCalls = 0;
    decidedApproval = null;
    remoteSession = false;
    revokedSessionId = null;
    MockWebSocket.instances = [];

    useJarvisStore.setState({
      activeModule: "overview",
      session: null,
      authLoading: true,
      authError: null,
      wsState: "disconnected",
      liveEvents: [],
      apiHealthy: false,
      globalError: null,
      emergencyStopNotice: null,
      telemetryHistory: [],
      tasks: [],
      approvals: [],
      auditLogs: [],
      jobs: [],
      providers: [],
    });

    vi.stubGlobal("WebSocket", MockWebSocket as unknown as typeof WebSocket);

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = (init?.method || "GET").toUpperCase();

      const jsonResp = (data: unknown, status = 200) =>
        new Response(JSON.stringify(data), {
          status,
          headers: { "Content-Type": "application/json" },
        });

      if (url.endsWith("/api/v1/auth/session")) {
        return jsonResp({
          authenticated,
          remote: remoteSession,
          auth_required: true,
          token_configured: true,
          tailscale_user: remoteSession ? "owner@tailnet" : null,
        });
      }
      if (url.endsWith("/api/v1/auth/login") && method === "POST") {
        const body = JSON.parse(String(init?.body || "{}")) as { token?: string };
        if (body.token === "valid-token") {
          authenticated = true;
          return jsonResp({ authenticated: true, expires_in_seconds: 3600 });
        }
        return jsonResp({ detail: "Invalid application token." }, 401);
      }
      if (url.endsWith("/health/detailed")) {
        return jsonResp(makeDetailedHealth());
      }
      if (url.startsWith("/api/v1/tasks")) {
        return jsonResp([
          {
            id: "tsk_demo1",
            goal: "Run nightly system telemetry check",
            objective: "Check metrics",
            session_id: "dashboard",
            status: "EXECUTING",
            harness: "jarvis",
            hermes_run_id: null,
            plan_source: "deterministic",
            clarification_needed: false,
            clarification_question: null,
            recalled_memory_ids: [],
            verification: null,
            result_summary: null,
            error: null,
            cancel_requested: false,
            steps: [],
            created_at: "2026-12-13T12:00:00Z",
            updated_at: "2026-12-13T12:00:00Z",
            completed_at: null,
          },
        ]);
      }
      if (url.startsWith("/api/v1/approvals/") && url.endsWith("/decision")) {
        const parts = url.split("/");
        const id = parts[parts.length - 2];
        const body = JSON.parse(String(init?.body || "{}")) as { approve: boolean };
        decidedApproval = { id, approve: body.approve };
        return jsonResp({
          id,
          action: "fs.write",
          tool_name: "fs.write",
          risk_level: "high",
          arguments: { path: "notes.txt" },
          reason: "Owner write",
          requested_by: "planner",
          status: body.approve ? "approved" : "denied",
          task_id: "tsk_demo1",
          action_hash: "deadbeef1234",
          owner_id: "owner",
          nonce: "nonce1",
          consumed_at: null,
          decision_by: "dashboard_owner",
          created_at: "2026-12-13T12:00:00Z",
          expires_at: "2026-12-13T13:00:00Z",
          decided_at: "2026-12-13T12:05:00Z",
        });
      }
      if (url.startsWith("/api/v1/approvals")) {
        return jsonResp([
          {
            id: "apr_001",
            action: "dev.modify",
            tool_name: "dev.modify",
            risk_level: "high",
            arguments: { rel_path: "app.py" },
            reason: "Modify source file",
            requested_by: "planner",
            status: decidedApproval ? (decidedApproval.approve ? "approved" : "denied") : "pending",
            task_id: "tsk_demo1",
            action_hash: "abcdef1234567890",
            owner_id: "owner",
            nonce: "n1",
            consumed_at: null,
            decision_by: null,
            created_at: "2026-12-13T12:00:00Z",
            expires_at: "2026-12-13T13:00:00Z",
            decided_at: null,
          },
        ]);
      }
      if (url.endsWith("/api/v1/security/posture")) {
        return jsonResp({
          standard_user_execution: true,
          privileged_process: false,
          localhost_bound: true,
          api_token_configured: true,
          sensitive_egress_blocked: true,
          paid_models_allowed: false,
          api_rate_limit: { max_requests: 120, window_seconds: 60 },
          tailscale: { enabled: true },
          telegram: { enabled: true },
        });
      }
      if (url.endsWith("/api/v1/system/emergency-stop") && method === "POST") {
        emergencyCalls += 1;
        return jsonResp({ emergency_stop: true, cancelled_tasks: ["tsk_demo1"] });
      }
      if (url.endsWith("/api/v1/remote/overview")) {
        return jsonResp({
          netbird: {
            enabled: true,
            cli_available: true,
            connected: true,
            management_connected: true,
            signal_connected: true,
            private_ip: "100.78.12.4",
            private_cidr: "100.78.12.4/16",
            hostname: "mohit-win-jarvis",
            fqdn: "mohit-win-jarvis.netbird.cloud",
            access_url: "https://mohit-win-jarvis.netbird.cloud/dashboard",
            peers_total: 2,
            peers_connected: 2,
            avg_latency_ms: 14.2,
            peers: [
              {
                fqdn: "mohit-macbook.netbird.cloud",
                ip: "100.78.12.9",
                status: "Connected",
                connection_type: "P2P",
                latency_ms: 14.2,
              },
            ],
            last_checked_at: "2026-12-13T12:00:00Z",
          },
          tailscale: { enabled: false },
          telegram: { enabled: true, connected: true },
          voice: makeDetailedHealth().checks.voice,
          devices: [
            {
              session_id: "sess_mac_01",
              channel: "netbird_web",
              device_name: "MacBook Pro Safari",
              remote_ip: "100.78.12.9",
              user_identity: "mohit",
              revoked: revokedSessionId === "sess_mac_01" ? 1 : 0,
              created_at: "2026-12-13T11:00:00Z",
              last_seen_at: "2026-12-13T12:00:00Z",
              last_command: "Check build status",
            },
          ],
          recent_commands: [
            {
              id: "rc_1",
              idempotency_key: "key-1",
              channel: "telegram",
              session_id: "telegram:1001",
              actor: "telegram:1001",
              command_text: "Summarize disk space",
              status: "completed",
              reply_summary: "450 GB free",
              task_id: null,
              created_at: "2026-12-13T12:00:00Z",
            },
          ],
          pending_approvals: [],
          network_history: [
            {
              id: 1,
              provider: "netbird",
              connected: 1,
              private_ip: "100.78.12.4",
              hostname: "mohit-win-jarvis",
              peers_connected: 2,
              avg_latency_ms: 14.2,
              event_note: "status_check",
              recorded_at: "2026-12-13T12:00:00Z",
            },
          ],
          notifications: [
            {
              id: "ntf_1",
              category: "system_startup",
              priority: "normal",
              title: "JARVIS Online",
              message: "Gateway initialized",
              channels: ["websocket"],
              delivered_channels: ["websocket"],
              acknowledged: 0,
              created_at: "2026-12-13T12:00:00Z",
            },
          ],
          notification_preferences: {
            quiet_start_hour: 23,
            quiet_end_hour: 7,
            muted_categories: [],
            dedup_window_seconds: 120,
          },
        });
      }
      if (url.includes("/api/v1/remote/devices/") && url.endsWith("/revoke") && method === "POST") {
        const parts = url.split("/");
        revokedSessionId = parts[parts.length - 2];
        return jsonResp({ session_id: revokedSessionId, revoked: true });
      }
      if (url.startsWith("/api/v1/dev/projects")) {
        if (remoteSession) {
          return jsonResp({ detail: "Computer-control endpoints are restricted to localhost." }, 403);
        }
        return jsonResp([]);
      }
      return jsonResp({});
    });

    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("renders authentication login gate and handles invalid/valid logins", async () => {
    authenticated = false;
    render(<App />);

    const input = await screen.findByPlaceholderText("Enter JARVIS_API_TOKEN...");
    fireEvent.change(input, { target: { value: "wrong-token" } });
    fireEvent.click(screen.getByRole("button", { name: /Authenticate Command Session/i }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Invalid application token.");

    fireEvent.change(input, { target: { value: "valid-token" } });
    fireEvent.click(screen.getByRole("button", { name: /Authenticate Command Session/i }));

    expect(await screen.findByText("23.4%")).toBeInTheDocument();
  });

  it("updates Voice Orb states live from WebSocket events", async () => {
    render(<App />);
    expect(await screen.findByTestId("voice-orb-state")).toHaveTextContent("Standby");
    expect(screen.getByText("23.4%")).toBeInTheDocument();
    expect(screen.getByText("37.5%")).toBeInTheDocument();

    const ws = MockWebSocket.instances[0];
    expect(ws).toBeDefined();

    for (const [raw, label] of [
      ["LISTENING", "Listening"],
      ["TRANSCRIBING", "Transcribing"],
      ["THINKING", "Thinking"],
      ["EXECUTING", "Executing"],
      ["SPEAKING", "Speaking"],
      ["ERROR", "Error"],
    ]) {
      act(() => {
        ws.emitEvent("voice.state_changed", { state: raw, detail: `Stage ${raw}` });
      });
      expect(screen.getByTestId("voice-orb-state")).toHaveTextContent(label);
    }
  });

  it("supports Approval Centre decisions and two-step Emergency Stop", async () => {
    render(<App />);
    await screen.findByText("23.4%");

    // Navigate to Approval Centre
    fireEvent.click(screen.getByRole("button", { name: /Approval Centre/i }));
    const approveBtn = await screen.findByTestId("approve-btn-apr_001");
    fireEvent.click(approveBtn);

    await waitFor(() => {
      expect(decidedApproval).toEqual({ id: "apr_001", approve: true });
    });

    // Two-step Emergency Stop safeguard
    const eStop = screen.getByTestId("emergency-stop-btn");
    fireEvent.click(eStop);
    expect(eStop).toHaveTextContent("CONFIRM E-STOP");
    fireEvent.click(eStop);

    await waitFor(() => {
      expect(emergencyCalls).toBe(1);
    });
    expect(await screen.findByText(/Emergency stop engaged/i)).toBeInTheDocument();
  });

  it("displays localhost restriction notice on remote Tailscale Projects view and opens mobile menu", async () => {
    remoteSession = true;
    render(<App />);
    await screen.findByText("23.4%");

    // Open mobile navigation drawer cleanly
    fireEvent.click(screen.getByLabelText("Open navigation menu"));
    const mobileNav = screen.getByLabelText("Mobile modules");
    expect(mobileNav).toBeInTheDocument();

    // Select Projects inside mobile menu and verify 403 remote block message
    const projectButtons = screen.getAllByRole("button", { name: /Projects/i });
    fireEvent.click(projectButtons[projectButtons.length - 1]);

    expect(
      await screen.findByText(/Software Dev & Workspace Controls Restricted to Localhost/i)
    ).toBeInTheDocument();
  });

  it("handles WebSocket disconnect reconnection state cleanly", async () => {
    render(<App />);
    await screen.findByText("23.4%");

    const ws = MockWebSocket.instances[0];
    expect(screen.getByText("WS CONNECTED")).toBeInTheDocument();

    act(() => {
      ws.close();
    });
    expect(await screen.findByText("WS RECONNECTING")).toBeInTheDocument();
  });

  it("renders Network & Devices NetBird telemetry, supports session revocation, and displays Remote Mic PTT", async () => {
    render(<App />);
    await screen.findByText("23.4%");
    expect(screen.getByTestId("remote-voice-turn-btn")).toHaveTextContent("Remote Mic PTT");

    fireEvent.click(screen.getByRole("button", { name: /Network & Devices/i }));
    expect(await screen.findByTestId("network-panel")).toBeInTheDocument();
    expect(
      screen.getAllByText(/mohit-win-jarvis\.netbird\.cloud/i).length
    ).toBeGreaterThanOrEqual(1);
    expect(screen.getByText("100.78.12.9")).toBeInTheDocument();
    expect(screen.getByText("MacBook Pro Safari")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("revoke-session-sess_mac_01"));
    await waitFor(() => {
      expect(revokedSessionId).toBe("sess_mac_01");
    });
    expect(await screen.findByText(/Revoked device session sess_mac_01/i)).toBeInTheDocument();
  });
});
