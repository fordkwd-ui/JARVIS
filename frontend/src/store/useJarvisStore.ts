import { create } from "zustand";
import { ApiError, jarvisApi } from "@/lib/api";
import { JarvisWebSocketClient, type WsConnectionState } from "@/lib/ws";
import type {
  AIUsageSummary,
  ApprovalRequestRecord,
  AuditRecord,
  DetailedHealth,
  EventEnvelope,
  ModuleId,
  NotificationRecord,
  ProviderStatus,
  RemoteOverview,
  ScheduledJobRecord,
  SecurityPosture,
  SessionStatus,
  SystemTelemetry,
  TaskRecord,
  TelemetryPoint,
  ToolSummary,
  VoiceState,
  VoiceStatus,
} from "@/types/jarvis";

interface JarvisStoreState {
  // Navigation & Auth
  activeModule: ModuleId;
  session: SessionStatus | null;
  authLoading: boolean;
  authError: string | null;

  // Realtime & Diagnostics
  wsState: WsConnectionState;
  liveEvents: EventEnvelope[];
  apiHealthy: boolean;
  lastSyncAt: string | null;
  globalError: string | null;
  emergencyStopNotice: string | null;

  // Core operational snapshots (strictly from backend APIs)
  detailedHealth: DetailedHealth | null;
  telemetry: SystemTelemetry | null;
  telemetryHistory: TelemetryPoint[];
  voiceStatus: VoiceStatus | null;
  voiceStateDetail: string;
  providers: ProviderStatus[];
  providerUsage: AIUsageSummary | null;
  tasks: TaskRecord[];
  approvals: ApprovalRequestRecord[];
  tools: ToolSummary[];
  jobs: ScheduledJobRecord[];
  auditLogs: AuditRecord[];
  securityPosture: SecurityPosture | null;
  remoteOverview: RemoteOverview | null;
  notifications: NotificationRecord[];

  // Actions
  setActiveModule: (mod: ModuleId) => void;
  setApiToken: (token: string) => Promise<void>;
  checkSession: () => Promise<void>;
  login: (token: string) => Promise<boolean>;
  logout: () => Promise<void>;
  refreshCore: () => Promise<void>;
  refreshRemoteOverview: () => Promise<void>;
  ackNotification: (id: string) => Promise<void>;
  refreshTelemetryOnly: () => Promise<void>;
  refreshTasks: () => Promise<void>;
  refreshApprovals: () => Promise<void>;
  refreshProviders: () => Promise<void>;
  refreshJobs: () => Promise<void>;
  refreshAudit: (filters?: { subsystem?: string; severity?: string; event_type?: string }) => Promise<void>;
  triggerEmergencyStop: () => Promise<void>;
  clearGlobalError: () => void;
  connectRealtime: () => void;
  disconnectRealtime: () => void;
}

let wsClient: JarvisWebSocketClient | null = null;
let refreshDebounceTimer: number | null = null;

function formatTimeLabel(iso: string): string {
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso.slice(11, 19);
  return dt.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

export const useJarvisStore = create<JarvisStoreState>((set, get) => ({
  activeModule: "overview",
  session: null,
  authLoading: true,
  authError: null,

  wsState: "disconnected",
  liveEvents: [],
  apiHealthy: false,
  lastSyncAt: null,
  globalError: null,
  emergencyStopNotice: null,

  detailedHealth: null,
  telemetry: null,
  telemetryHistory: [],
  voiceStatus: null,
  voiceStateDetail: "",
  providers: [],
  providerUsage: null,
  tasks: [],
  approvals: [],
  tools: [],
  jobs: [],
  auditLogs: [],
  securityPosture: null,
  remoteOverview: null,
  notifications: [],

  setActiveModule: (mod) => set({ activeModule: mod }),

  clearGlobalError: () => set({ globalError: null }),

  setApiToken: async (token) => {
    jarvisApi.setToken(token);
    await get().checkSession();
  },

  checkSession: async () => {
    set({ authLoading: true, authError: null });
    try {
      const session = await jarvisApi.getAuthSession();
      set({ session, authLoading: false, apiHealthy: true });
      if (!session.auth_required || session.authenticated) {
        await get().refreshCore();
        get().connectRealtime();
      }
    } catch (err) {
      const msg = err instanceof ApiError ? err.detail : "Unable to reach JARVIS backend.";
      set({ authLoading: false, authError: msg, apiHealthy: false });
    }
  },

  login: async (token) => {
    set({ authLoading: true, authError: null });
    try {
      await jarvisApi.login(token);
      jarvisApi.setToken(token);
      const session = await jarvisApi.getAuthSession();
      set({ session, authLoading: false, apiHealthy: true });
      await get().refreshCore();
      get().connectRealtime();
      return true;
    } catch (err) {
      const msg = err instanceof ApiError ? err.detail : "Authentication failed.";
      set({ authLoading: false, authError: msg });
      return false;
    }
  },

  logout: async () => {
    get().disconnectRealtime();
    try {
      await jarvisApi.logout();
    } catch {
      // Clear local session regardless.
    }
    jarvisApi.setToken("");
    set({
      session: {
        authenticated: false,
        remote: get().session?.remote ?? false,
        auth_required: true,
        token_configured: true,
        tailscale_user: get().session?.tailscale_user ?? null,
      },
    });
  },

  refreshCore: async () => {
    try {
      const [detailed, tasks, approvals, posture, remoteOverview] = await Promise.all([
        jarvisApi.getDetailedHealth(),
        jarvisApi.listTasks(40),
        jarvisApi.listApprovals(undefined, 60),
        jarvisApi.getSecurityPosture(),
        jarvisApi.getRemoteOverview().catch(() => null),
      ]);

      const pt: TelemetryPoint = {
        time: formatTimeLabel(detailed.telemetry.collected_at_utc),
        cpu_percent: Number(detailed.telemetry.cpu_percent.toFixed(1)),
        memory_percent: Number(detailed.telemetry.memory_percent.toFixed(1)),
        process_rss_mb: Number(detailed.telemetry.process_rss_mb.toFixed(1)),
      };

      set((state) => ({
        apiHealthy: true,
        globalError: null,
        lastSyncAt: detailed.timestamp_utc,
        detailedHealth: detailed,
        telemetry: detailed.telemetry,
        telemetryHistory: [...state.telemetryHistory.slice(-29), pt],
        voiceStatus: detailed.checks.voice,
        providers: detailed.checks.cloud_ai_providers,
        providerUsage: detailed.checks.cloud_ai_usage,
        tasks,
        approvals,
        securityPosture: posture,
        remoteOverview: remoteOverview ?? state.remoteOverview,
        notifications: remoteOverview?.notifications ?? state.notifications,
      }));
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        await get().checkSession();
        return;
      }
      const msg = err instanceof ApiError ? err.detail : "Failed to synchronize JARVIS telemetry.";
      set({ globalError: msg, apiHealthy: false });
    }
  },

  refreshRemoteOverview: async () => {
    try {
      const remoteOverview = await jarvisApi.getRemoteOverview();
      set({
        remoteOverview,
        notifications: remoteOverview.notifications,
      });
    } catch {
      // Optional during offline/test mocks
    }
  },

  ackNotification: async (id) => {
    try {
      await jarvisApi.ackNotification(id);
      set((state) => ({
        notifications: state.notifications.map((n) =>
          n.id === id ? { ...n, acknowledged: 1 } : n
        ),
        remoteOverview: state.remoteOverview
          ? {
              ...state.remoteOverview,
              notifications: state.remoteOverview.notifications.map((n) =>
                n.id === id ? { ...n, acknowledged: 1 } : n
              ),
            }
          : null,
      }));
    } catch (err) {
      set({
        globalError: err instanceof ApiError ? err.detail : "Failed to acknowledge notification.",
      });
    }
  },

  refreshTelemetryOnly: async () => {
    try {
      const telemetry = await jarvisApi.getTelemetry();
      const pt: TelemetryPoint = {
        time: formatTimeLabel(telemetry.collected_at_utc),
        cpu_percent: Number(telemetry.cpu_percent.toFixed(1)),
        memory_percent: Number(telemetry.memory_percent.toFixed(1)),
        process_rss_mb: Number(telemetry.process_rss_mb.toFixed(1)),
      };
      set((state) => ({
        apiHealthy: true,
        telemetry,
        lastSyncAt: telemetry.collected_at_utc,
        telemetryHistory: [...state.telemetryHistory.slice(-29), pt],
      }));
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        await get().checkSession();
      }
    }
  },

  refreshTasks: async () => {
    try {
      const tasks = await jarvisApi.listTasks(50);
      set({ tasks });
    } catch (err) {
      set({ globalError: err instanceof ApiError ? err.detail : "Failed to load tasks." });
    }
  },

  refreshApprovals: async () => {
    try {
      const approvals = await jarvisApi.listApprovals(undefined, 80);
      set({ approvals });
    } catch (err) {
      set({ globalError: err instanceof ApiError ? err.detail : "Failed to load approvals." });
    }
  },

  refreshProviders: async () => {
    try {
      const [providers, providerUsage] = await Promise.all([
        jarvisApi.listProviders(),
        jarvisApi.getProviderUsage(),
      ]);
      set({ providers, providerUsage });
    } catch (err) {
      set({ globalError: err instanceof ApiError ? err.detail : "Failed to load providers." });
    }
  },

  refreshJobs: async () => {
    try {
      const jobs = await jarvisApi.listJobs();
      set({ jobs });
    } catch (err) {
      set({ globalError: err instanceof ApiError ? err.detail : "Failed to load scheduled jobs." });
    }
  },

  refreshAudit: async (filters) => {
    try {
      const auditLogs = await jarvisApi.listAuditLogs({ limit: 100, ...filters });
      set({ auditLogs });
    } catch (err) {
      set({ globalError: err instanceof ApiError ? err.detail : "Failed to load audit logs." });
    }
  },

  triggerEmergencyStop: async () => {
    try {
      const result = await jarvisApi.triggerEmergencyStop();
      const cancelled = Array.isArray(result.cancelled_tasks) ? result.cancelled_tasks.length : 0;
      set({
        emergencyStopNotice: `Emergency stop engaged: halted active execution and requested cancellation for ${cancelled} running task(s).`,
      });
      await Promise.all([get().refreshTasks(), get().refreshApprovals(), get().refreshCore()]);
    } catch (err) {
      set({
        globalError: err instanceof ApiError ? err.detail : "Emergency stop request failed.",
      });
    }
  },

  connectRealtime: () => {
    if (!wsClient) {
      wsClient = new JarvisWebSocketClient({
        getToken: () => jarvisApi.getToken(),
        onState: (wsState) => set({ wsState }),
        onEvent: (envelope) => {
          set((state) => ({
            liveEvents: [envelope, ...state.liveEvents].slice(0, 120),
          }));

          if (envelope.topic === "voice.state_changed") {
            const nextState = String(envelope.payload.state || "STANDBY") as VoiceState;
            const detail = String(envelope.payload.detail || "");
            set((state) => ({
              voiceStateDetail: detail,
              voiceStatus: state.voiceStatus
                ? { ...state.voiceStatus, state: nextState }
                : state.voiceStatus,
            }));
          } else if (envelope.topic === "system.emergency_stop") {
            set({
              emergencyStopNotice: "System Emergency Stop broadcast received via EventBus.",
            });
          }

          if (
            envelope.topic.startsWith("task.") ||
            envelope.topic.startsWith("approval.") ||
            envelope.topic === "ai.completion" ||
            envelope.topic.startsWith("scheduler.") ||
            envelope.topic.startsWith("network.") ||
            envelope.topic === "notification.created"
          ) {
            if (refreshDebounceTimer !== null) {
              window.clearTimeout(refreshDebounceTimer);
            }
            refreshDebounceTimer = window.setTimeout(() => {
              void get().refreshTasks();
              void get().refreshApprovals();
              void get().refreshProviders();
              void get().refreshRemoteOverview();
            }, 350);
          }
        },
      });
    }
    wsClient.connect();
  },

  disconnectRealtime: () => {
    if (refreshDebounceTimer !== null) {
      window.clearTimeout(refreshDebounceTimer);
      refreshDebounceTimer = null;
    }
    if (wsClient) {
      wsClient.disconnect();
    }
  },
}));
