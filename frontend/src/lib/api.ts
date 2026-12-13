import type {
  AIUsageSummary,
  ApprovalRequestRecord,
  ApprovalStatus,
  AudioDevicesResponse,
  AuditRecord,
  BackupInfo,
  ConversationTurn,
  CredentialsStatusResponse,
  DetailedHealth,
  DeviceSessionRecord,
  HermesStatus,
  JobExecutionRecord,
  MemoryRecord,
  MemorySearchResult,
  NetBirdStatus,
  NotificationPreferences,
  NotificationRecord,
  OrchestrationResponse,
  ProjectRecord,
  ProviderStatus,
  RemoteOverview,
  RepoAnalysis,
  ScheduledJobRecord,
  SecurityPosture,
  SessionStatus,
  SystemTelemetry,
  TaskRecord,
  ToolSummary,
  UserPreference,
  VoiceStatus,
  VoiceTurnResult,
} from "@/types/jarvis";

export class ApiError extends Error {
  status: number;
  detail: string;
  retryAfterSeconds?: number;

  constructor(status: number, detail: string, retryAfterSeconds?: number) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

const TOKEN_STORAGE_KEY = "jarvis_session_api_token";

export function loadStoredToken(): string {
  try {
    return sessionStorage.getItem(TOKEN_STORAGE_KEY) || "";
  } catch {
    return "";
  }
}

export function saveStoredToken(token: string): void {
  try {
    if (token.trim()) {
      sessionStorage.setItem(TOKEN_STORAGE_KEY, token.trim());
    } else {
      sessionStorage.removeItem(TOKEN_STORAGE_KEY);
    }
  } catch {
    // Ignore storage unavailability in constrained browser modes.
  }
}

class JarvisApiClient {
  private token = loadStoredToken();

  setToken(token: string): void {
    this.token = token.trim();
    saveStoredToken(this.token);
  }

  getToken(): string {
    return this.token;
  }

  private headers(extra?: Record<string, string>): Record<string, string> {
    const hdrs: Record<string, string> = {
      "Content-Type": "application/json",
      ...extra,
    };
    if (this.token) {
      hdrs["Authorization"] = `Bearer ${this.token}`;
    }
    return hdrs;
  }

  async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const resp = await fetch(path, {
      ...init,
      credentials: "include",
      headers: this.headers((init.headers as Record<string, string>) || undefined),
    });

    const text = await resp.text();
    let parsed: unknown = null;
    if (text) {
      try {
        parsed = JSON.parse(text);
      } catch {
        parsed = text;
      }
    }

    if (!resp.ok) {
      const retryHdr = resp.headers.get("retry-after");
      const retrySec = retryHdr ? Number.parseInt(retryHdr, 10) : undefined;
      const detail =
        typeof parsed === "object" && parsed !== null && "detail" in parsed
          ? String((parsed as { detail: unknown }).detail)
          : typeof parsed === "string" && parsed
            ? parsed
            : `HTTP ${resp.status}`;
      throw new ApiError(resp.status, detail, Number.isFinite(retrySec) ? retrySec : undefined);
    }

    return parsed as T;
  }

  // Auth
  getAuthSession(): Promise<SessionStatus> {
    return this.request<SessionStatus>("/api/v1/auth/session");
  }

  login(token: string): Promise<{ authenticated: boolean; expires_in_seconds: number }> {
    return this.request("/api/v1/auth/login", {
      method: "POST",
      body: JSON.stringify({ token }),
    });
  }

  logout(): Promise<{ authenticated: boolean }> {
    return this.request("/api/v1/auth/logout", { method: "POST" });
  }

  // Health & System
  getDetailedHealth(): Promise<DetailedHealth> {
    return this.request<DetailedHealth>("/health/detailed");
  }

  getTelemetry(): Promise<SystemTelemetry> {
    return this.request<SystemTelemetry>("/api/v1/system/telemetry");
  }

  getSecurityPosture(): Promise<SecurityPosture> {
    return this.request<SecurityPosture>("/api/v1/security/posture");
  }

  triggerEmergencyStop(): Promise<Record<string, unknown>> {
    return this.request<Record<string, unknown>>("/api/v1/system/emergency-stop", {
      method: "POST",
    });
  }

  // Chat & Sessions
  sendChat(payload: {
    request_id: string;
    message: string;
    session_id: string;
    route?: "auto" | "cloud_ai" | "hermes";
    preferred_provider?: string | null;
    model?: string | null;
    enable_tools?: boolean;
  }): Promise<OrchestrationResponse> {
    return this.request<OrchestrationResponse>("/api/v1/chat", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  }

  async streamChat(
    payload: {
      request_id: string;
      message: string;
      session_id: string;
      route?: "auto" | "cloud_ai" | "hermes";
      preferred_provider?: string | null;
      model?: string | null;
      enable_tools?: boolean;
    },
    onEvent: (eventName: string, data: Record<string, unknown>) => void,
    signal?: AbortSignal
  ): Promise<void> {
    const resp = await fetch("/api/v1/chat/stream", {
      method: "POST",
      credentials: "include",
      headers: this.headers(),
      body: JSON.stringify(payload),
      signal,
    });
    if (!resp.ok || !resp.body) {
      const msg = await resp.text();
      throw new ApiError(resp.status, msg || `Stream failed (${resp.status})`);
    }
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const blocks = buffer.split("\n\n");
      buffer = blocks.pop() ?? "";
      for (const block of blocks) {
        let eventName = "message";
        let dataLine = "";
        for (const line of block.split("\n")) {
          if (line.startsWith("event:")) {
            eventName = line.slice(6).trim();
          } else if (line.startsWith("data:")) {
            dataLine += line.slice(5).trim();
          }
        }
        if (dataLine) {
          try {
            onEvent(eventName, JSON.parse(dataLine) as Record<string, unknown>);
          } catch {
            onEvent(eventName, { raw: dataLine });
          }
        }
      }
    }
  }

  cancelChat(requestId: string): Promise<{ request_id: string; cancelled: boolean }> {
    return this.request(`/api/v1/chat/cancel/${encodeURIComponent(requestId)}`, {
      method: "POST",
    });
  }

  getSessionHistory(sessionId: string, limit = 30): Promise<ConversationTurn[]> {
    return this.request<ConversationTurn[]>(
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/history?limit=${limit}`
    );
  }

  // Tasks
  listTasks(limit = 30): Promise<TaskRecord[]> {
    return this.request<TaskRecord[]>(`/api/v1/tasks?limit=${limit}`);
  }

  createTask(payload: {
    goal: string;
    session_id?: string;
    use_ai?: boolean;
  }): Promise<TaskRecord> {
    return this.request<TaskRecord>("/api/v1/tasks", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  }

  runHarnessTask(payload: { command: string; session_id?: string }): Promise<TaskRecord> {
    return this.request<TaskRecord>("/api/v1/tasks/run", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  }

  executeTask(taskId: string, payload?: { approval_id?: string | null; allow_external_retry?: boolean }): Promise<TaskRecord> {
    return this.request<TaskRecord>(`/api/v1/tasks/${encodeURIComponent(taskId)}/execute`, {
      method: "POST",
      body: JSON.stringify(payload || {}),
    });
  }

  cancelTask(taskId: string): Promise<TaskRecord> {
    return this.request<TaskRecord>(`/api/v1/tasks/${encodeURIComponent(taskId)}/cancel`, {
      method: "POST",
      body: JSON.stringify({ actor: "dashboard_owner" }),
    });
  }

  // Providers & Hermes
  listProviders(): Promise<ProviderStatus[]> {
    return this.request<ProviderStatus[]>("/api/v1/providers");
  }

  getProviderModels(): Promise<Record<string, string[]>> {
    return this.request<Record<string, string[]>>("/api/v1/providers/models");
  }

  getProviderUsage(): Promise<AIUsageSummary> {
    return this.request<AIUsageSummary>("/api/v1/providers/usage");
  }

  probeProviders(): Promise<Record<string, unknown>> {
    return this.request<Record<string, unknown>>("/api/v1/providers/probe", { method: "POST" });
  }

  getCredentialsStatus(): Promise<CredentialsStatusResponse> {
    return this.request<CredentialsStatusResponse>("/api/v1/credentials/status");
  }

  storeCredential(target: string, secret: string): Promise<{ target: string; stored: boolean; backend: string }> {
    return this.request(`/api/v1/credentials/${encodeURIComponent(target)}`, {
      method: "PUT",
      body: JSON.stringify({ secret }),
    });
  }

  deleteCredential(target: string): Promise<{ target: string; deleted: boolean }> {
    return this.request(`/api/v1/credentials/${encodeURIComponent(target)}`, {
      method: "DELETE",
    });
  }

  getHermesStatus(): Promise<HermesStatus> {
    return this.request<HermesStatus>("/api/v1/hermes/status");
  }

  // Tools
  listTools(): Promise<ToolSummary[]> {
    return this.request<ToolSummary[]>("/api/v1/tools");
  }

  async executeTool(
    toolName: string,
    argumentsObj: Record<string, unknown>,
    approvalId?: string | null
  ): Promise<{ httpStatus: number; data: Record<string, unknown> }> {
    const resp = await fetch(`/api/v1/tools/${encodeURIComponent(toolName)}/execute`, {
      method: "POST",
      credentials: "include",
      headers: this.headers(),
      body: JSON.stringify({
        arguments: argumentsObj,
        actor: "dashboard_owner",
        session_id: "dashboard",
        approval_id: approvalId || null,
      }),
    });
    const parsed = (await resp.json()) as Record<string, unknown>;
    if (!resp.ok && resp.status !== 202) {
      throw new ApiError(resp.status, String(parsed.detail || `Tool execution failed (${resp.status})`));
    }
    return { httpStatus: resp.status, data: parsed };
  }

  // Approvals
  listApprovals(statusFilter?: ApprovalStatus, limit = 50): Promise<ApprovalRequestRecord[]> {
    const qs = new URLSearchParams({ limit: String(limit) });
    if (statusFilter) qs.set("status", statusFilter);
    return this.request<ApprovalRequestRecord[]>(`/api/v1/approvals?${qs.toString()}`);
  }

  decideApproval(
    approvalId: string,
    approve: boolean,
    note = ""
  ): Promise<ApprovalRequestRecord> {
    return this.request<ApprovalRequestRecord>(
      `/api/v1/approvals/${encodeURIComponent(approvalId)}/decision`,
      {
        method: "POST",
        body: JSON.stringify({ approve, decision_by: "dashboard_owner", note }),
      }
    );
  }

  // Memory & Backups
  searchMemory(q: string, namespace?: string, limit = 20): Promise<MemorySearchResult[]> {
    const qs = new URLSearchParams({ q, limit: String(limit) });
    if (namespace) qs.set("namespace", namespace);
    return this.request<MemorySearchResult[]>(`/api/v1/memory/search?${qs.toString()}`);
  }

  getRecentMemories(limit = 20): Promise<MemoryRecord[]> {
    return this.request<MemoryRecord[]>(`/api/v1/memory/recent?limit=${limit}`);
  }

  storeMemory(payload: {
    content: string;
    key?: string;
    namespace?: string;
    tags?: string[];
    importance?: number;
    restricted?: boolean;
    user_confirmed?: boolean;
  }): Promise<MemoryRecord> {
    return this.request<MemoryRecord>("/api/v1/memory", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  }

  listPreferences(): Promise<UserPreference[]> {
    return this.request<UserPreference[]>("/api/v1/memory/preferences");
  }

  setPreference(key: string, value: unknown, category = "general"): Promise<UserPreference> {
    return this.request<UserPreference>(`/api/v1/memory/preferences/${encodeURIComponent(key)}`, {
      method: "PUT",
      body: JSON.stringify({ value, category, confirmed: true }),
    });
  }

  deletePreference(key: string): Promise<{ deleted: boolean; key: string }> {
    return this.request(`/api/v1/memory/preferences/${encodeURIComponent(key)}`, {
      method: "DELETE",
    });
  }

  listBackups(): Promise<BackupInfo[]> {
    return this.request<BackupInfo[]>("/api/v1/memory/backups");
  }

  createBackup(label = "dashboard_manual"): Promise<BackupInfo> {
    return this.request<BackupInfo>("/api/v1/memory/backup", {
      method: "POST",
      body: JSON.stringify({ label }),
    });
  }

  runRetention(): Promise<Record<string, number>> {
    return this.request<Record<string, number>>("/api/v1/memory/retention/run", {
      method: "POST",
    });
  }

  // Dev Projects & Office
  listProjects(): Promise<ProjectRecord[]> {
    return this.request<ProjectRecord[]>("/api/v1/dev/projects");
  }

  registerProject(payload: {
    name: string;
    root_path: string;
    deploy_url?: string | null;
  }): Promise<ProjectRecord> {
    return this.request<ProjectRecord>("/api/v1/dev/projects", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  }

  analyzeProject(projectId: string): Promise<RepoAnalysis> {
    return this.request<RepoAnalysis>(`/api/v1/dev/projects/${encodeURIComponent(projectId)}/analyze`);
  }

  getProjectDiff(projectId: string): Promise<Record<string, unknown>> {
    return this.request<Record<string, unknown>>(
      `/api/v1/dev/projects/${encodeURIComponent(projectId)}/diff`
    );
  }

  verifyProject(projectId: string): Promise<Record<string, unknown>> {
    return this.request<Record<string, unknown>>(
      `/api/v1/dev/projects/${encodeURIComponent(projectId)}/verify`,
      { method: "POST", body: JSON.stringify({}) }
    );
  }

  getOfficeStatus(): Promise<Record<string, unknown>> {
    return this.request<Record<string, unknown>>("/api/v1/office/status");
  }

  // Scheduler
  listJobs(): Promise<ScheduledJobRecord[]> {
    return this.request<ScheduledJobRecord[]>("/api/v1/jobs");
  }

  listRecentJobExecutions(limit = 25): Promise<JobExecutionRecord[]> {
    return this.request<JobExecutionRecord[]>(`/api/v1/jobs/executions/recent?limit=${limit}`);
  }

  getSchedulerEngineStatus(): Promise<Record<string, unknown>> {
    return this.request<Record<string, unknown>>("/api/v1/jobs/status/engine");
  }

  interpretSchedule(command: string, confirm: boolean): Promise<Record<string, unknown>> {
    return this.request<Record<string, unknown>>("/api/v1/jobs/interpret", {
      method: "POST",
      body: JSON.stringify({ command, confirm, use_ai: true }),
    });
  }

  pauseJob(jobId: string): Promise<ScheduledJobRecord> {
    return this.request<ScheduledJobRecord>(`/api/v1/jobs/${encodeURIComponent(jobId)}/pause`, {
      method: "POST",
    });
  }

  resumeJob(jobId: string): Promise<ScheduledJobRecord> {
    return this.request<ScheduledJobRecord>(`/api/v1/jobs/${encodeURIComponent(jobId)}/resume`, {
      method: "POST",
    });
  }

  runJobNow(jobId: string): Promise<ScheduledJobRecord> {
    return this.request<ScheduledJobRecord>(`/api/v1/jobs/${encodeURIComponent(jobId)}/run`, {
      method: "POST",
    });
  }

  deleteJob(jobId: string): Promise<{ deleted: boolean; id: string }> {
    return this.request(`/api/v1/jobs/${encodeURIComponent(jobId)}`, { method: "DELETE" });
  }

  // Audit
  listAuditLogs(params: {
    limit?: number;
    subsystem?: string;
    severity?: string;
    event_type?: string;
  }): Promise<AuditRecord[]> {
    const qs = new URLSearchParams({ limit: String(params.limit || 80) });
    if (params.subsystem) qs.set("subsystem", params.subsystem);
    if (params.severity) qs.set("severity", params.severity);
    if (params.event_type) qs.set("event_type", params.event_type);
    return this.request<AuditRecord[]>(`/api/v1/audit?${qs.toString()}`);
  }

  // Voice & Audio Config
  getVoiceStatus(): Promise<VoiceStatus> {
    return this.request<VoiceStatus>("/api/v1/voice/status");
  }

  startVoice(): Promise<VoiceStatus> {
    return this.request<VoiceStatus>("/api/v1/voice/start", { method: "POST" });
  }

  stopVoice(): Promise<VoiceStatus> {
    return this.request<VoiceStatus>("/api/v1/voice/stop", { method: "POST" });
  }

  pushToTalk(): Promise<Record<string, unknown>> {
    return this.request<Record<string, unknown>>("/api/v1/voice/push-to-talk", { method: "POST" });
  }

  stopSpeaking(): Promise<{ stopped: boolean }> {
    return this.request("/api/v1/voice/stop-speaking", { method: "POST" });
  }

  calibrateNoise(durationSeconds = 1.2): Promise<{ noise_floor_rms: number }> {
    return this.request("/api/v1/voice/calibrate", {
      method: "POST",
      body: JSON.stringify({ duration_seconds: durationSeconds }),
    });
  }

  getAudioDevices(): Promise<AudioDevicesResponse> {
    return this.request<AudioDevicesResponse>("/api/v1/voice/devices");
  }

  selectAudioDevices(inputDevice: string | null, outputDevice: string | null): Promise<AudioDevicesResponse> {
    return this.request<AudioDevicesResponse>("/api/v1/voice/devices", {
      method: "PUT",
      body: JSON.stringify({ input_device: inputDevice, output_device: outputDevice }),
    });
  }

  updateVoiceSensitivity(patch: {
    wake_threshold?: number;
    vad_threshold?: number;
    mic_gain?: number;
    followup_seconds?: number;
    barge_in_enabled?: boolean;
    language?: string;
  }): Promise<VoiceStatus> {
    return this.request<VoiceStatus>("/api/v1/voice/sensitivity", {
      method: "PATCH",
      body: JSON.stringify(patch),
    });
  }

  transcribePcm16(pcm16Base64: string, sessionId: string, speakReply = false): Promise<VoiceTurnResult> {
    return this.request<VoiceTurnResult>("/api/v1/voice/transcribe", {
      method: "POST",
      body: JSON.stringify({
        pcm16_base64: pcm16Base64,
        session_id: sessionId,
        speak_reply: speakReply,
      }),
    });
  }

  remoteVoiceTurn(
    pcm16Base64: string,
    sessionId: string,
    returnAudio = true
  ): Promise<VoiceTurnResult> {
    return this.request<VoiceTurnResult>("/api/v1/voice/remote-turn", {
      method: "POST",
      body: JSON.stringify({
        pcm16_base64: pcm16Base64,
        session_id: sessionId,
        return_audio: returnAudio,
      }),
    });
  }

  // Remote Network, Device Gateway & Notifications
  getRemoteOverview(): Promise<RemoteOverview> {
    return this.request<RemoteOverview>("/api/v1/remote/overview");
  }

  refreshNetBird(): Promise<NetBirdStatus> {
    return this.request<NetBirdStatus>("/api/v1/remote/netbird/refresh", { method: "POST" });
  }

  reconnectNetBird(): Promise<Record<string, unknown>> {
    return this.request<Record<string, unknown>>("/api/v1/remote/netbird/reconnect", {
      method: "POST",
    });
  }

  listDeviceSessions(): Promise<DeviceSessionRecord[]> {
    return this.request<DeviceSessionRecord[]>("/api/v1/remote/devices");
  }

  revokeDeviceSession(sessionId: string): Promise<{ session_id: string; revoked: boolean }> {
    return this.request<{ session_id: string; revoked: boolean }>(
      `/api/v1/remote/devices/${encodeURIComponent(sessionId)}/revoke`,
      { method: "POST" }
    );
  }

  listNotifications(limit = 40): Promise<NotificationRecord[]> {
    return this.request<NotificationRecord[]>(`/api/v1/notifications?limit=${limit}`);
  }

  ackNotification(notificationId: string): Promise<{ id: string; acknowledged: boolean }> {
    return this.request<{ id: string; acknowledged: boolean }>(
      `/api/v1/notifications/${encodeURIComponent(notificationId)}/ack`,
      { method: "POST" }
    );
  }

  updateNotificationPreferences(patch: {
    quiet_start_hour?: number | null;
    quiet_end_hour?: number | null;
    muted_categories?: string[];
  }): Promise<NotificationPreferences> {
    return this.request<NotificationPreferences>("/api/v1/notifications/preferences", {
      method: "PUT",
      body: JSON.stringify(patch),
    });
  }
}

export const jarvisApi = new JarvisApiClient();
