export type ModuleId =
  | "overview"
  | "network"
  | "conversation"
  | "tasks"
  | "providers"
  | "tools"
  | "memory"
  | "projects"
  | "scheduler"
  | "approvals"
  | "audit"
  | "settings";

export type VoiceState =
  | "STANDBY"
  | "WAKE_DETECTED"
  | "LISTENING"
  | "TRANSCRIBING"
  | "THINKING"
  | "EXECUTING"
  | "SPEAKING"
  | "ERROR";

export type TaskStatus =
  | "QUEUED"
  | "PLANNING"
  | "AWAITING_APPROVAL"
  | "EXECUTING"
  | "VERIFYING"
  | "COMPLETED"
  | "FAILED"
  | "CANCELLED"
  | "INTERRUPTED";

export type StepStatus =
  | "PENDING"
  | "EXECUTING"
  | "AWAITING_APPROVAL"
  | "COMPLETED"
  | "FAILED"
  | "CANCELLED"
  | "INTERRUPTED"
  | "SKIPPED";

export type ApprovalStatus = "pending" | "approved" | "denied" | "expired";
export type RiskLevel = "low" | "medium" | "high" | "critical";
export type PermissionLevel = 1 | 2 | 3 | 4;

export interface SessionStatus {
  authenticated: boolean;
  remote: boolean;
  auth_required: boolean;
  token_configured: boolean;
  tailscale_user: string | null;
}

export interface SystemTelemetry {
  hostname: string;
  platform: string;
  python_version: string;
  cpu_count_logical: number;
  cpu_percent: number;
  memory_total_mb: number;
  memory_available_mb: number;
  memory_percent: number;
  disk_path: string;
  disk_total_gb: floatOrNum;
  disk_free_gb: number;
  disk_percent: number;
  process_pid: number;
  process_rss_mb: number;
  process_uptime_seconds: number;
  boot_time_utc: string;
  collected_at_utc: string;
}

type floatOrNum = number;

export interface TelemetryPoint {
  time: string;
  cpu_percent: number;
  memory_percent: number;
  process_rss_mb: number;
}

export interface ProviderStatus {
  name: string;
  configured: boolean;
  credential_source: string;
  default_model: string;
  allow_paid_models: boolean;
  healthy: boolean;
  consecutive_failures: number;
  cooldown_until_epoch: number | null;
  last_error: string | null;
}

export interface AIUsageSummaryRow {
  provider: string;
  model: string;
  total_requests: number;
  completed_requests: number;
  failed_requests: number;
  rate_limited_requests: number;
  cancelled_requests: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
}

export interface AIUsageSummary {
  total_requests: number;
  total_tokens: number;
  prompt_tokens: number;
  completion_tokens: number;
  breakdown: AIUsageSummaryRow[];
}

export interface CredentialStatusEntry {
  configured: boolean;
  source: string;
}

export interface CredentialsStatusResponse {
  backend: string;
  available: boolean;
  credentials: Record<string, CredentialStatusEntry>;
}

export interface HermesStatus {
  mode: string;
  enabled: boolean;
  available: boolean;
  endpoint?: string | null;
  detail?: string | null;
  version?: string | null;
  [key: string]: unknown;
}

export interface VoiceStatus {
  enabled: boolean;
  listening_active: boolean;
  state: VoiceState;
  wake_phrase: string;
  wake_model_verified: boolean;
  wake_model_path: string | null;
  vad_backend: string;
  vad_available: boolean;
  tts_backend: string;
  tts_available: boolean;
  voices: string[];
  stt_backend: string;
  stt_available: boolean;
  stt_model: string;
  stt_compute_type: string;
  available_stt_engines: string[];
  language_mode: string;
  noise_floor_rms: number;
  mic_gain: number;
  wake_threshold: number;
  vad_threshold: number;
  followup_seconds: number;
  barge_in_enabled: boolean;
  selected_input_device: string;
  selected_output_device: string;
  retain_audio: boolean;
  cloud_stt_enabled: boolean;
  dropped_audio_frames: number;
  reconnect_count: number;
  last_error: string | null;
}

export interface AudioDeviceInfo {
  index: number;
  name: string;
  hostapi: string;
  max_input_channels: number;
  max_output_channels: number;
  default_samplerate: number;
  is_default_input: boolean;
  is_default_output: boolean;
}

export interface AudioDevicesResponse {
  input_devices: AudioDeviceInfo[];
  output_devices: AudioDeviceInfo[];
  sapi_voices: string[];
  sapi_outputs: string[];
  selected_input_device: string;
  selected_output_device: string;
}

export interface VoiceTurnResult {
  transcript: string;
  detected_language: string | null;
  language_probability: number | null;
  action: string;
  reply: string;
  barge_in_interrupted: boolean;
  audio_base64?: string | null;
  audio_mime?: string | null;
}

export interface DetailedHealth {
  status: string;
  app: string;
  version: string;
  policy: {
    cloud_only_reasoning: boolean;
    local_llms_allowed: boolean;
    ollama_allowed: boolean;
    allow_paid_models: boolean;
    credential_store_backend: string;
    sensitive_egress_blocked: boolean;
    standard_user_execution: boolean;
    permission_levels_enforced: number[];
  };
  checks: {
    database: { healthy: boolean; [key: string]: unknown };
    cloud_ai_providers: ProviderStatus[];
    cloud_ai_usage: AIUsageSummary;
    hermes: HermesStatus;
    tools_registered: number;
    scheduler: Record<string, unknown>;
    voice: VoiceStatus;
    windows_automation: Record<string, unknown>;
    browser_automation: Record<string, unknown>;
    telegram: Record<string, unknown>;
    tailscale: Record<string, unknown>;
    netbird?: NetBirdStatus;
    notifications?: Record<string, unknown>;
    websocket_subscribers: number;
  };
  telemetry: SystemTelemetry;
  timestamp_utc: string;
}

export interface NetBirdPeer {
  fqdn: string;
  ip: string;
  status: string;
  connection_type: string;
  latency_ms: number | null;
  transfer_rx?: number | null;
  transfer_tx?: number | null;
  last_handshake?: string | null;
}

export interface NetBirdStatus {
  enabled: boolean;
  cli_available: boolean;
  connected: boolean;
  daemon_status?: string;
  management_connected?: boolean;
  signal_connected?: boolean;
  private_ip: string | null;
  private_cidr?: string | null;
  hostname: string | null;
  fqdn: string | null;
  access_url: string | null;
  peers_total: number;
  peers_connected: number;
  avg_latency_ms: number | null;
  peers: NetBirdPeer[];
  reconnect_attempts?: number;
  last_checked_at?: string | null;
  error?: string | null;
}

export interface DeviceSessionRecord {
  session_id: string;
  channel: string;
  device_name: string;
  device_type?: string;
  client_ip?: string | null;
  netbird_ip?: string | null;
  remote_ip?: string | null;
  user_identity?: string | null;
  user_agent?: string | null;
  revoked: number;
  created_at: string;
  last_seen_at: string;
  last_command: string | null;
}

export interface RemoteCommandRecord {
  id: string;
  idempotency_key: string | null;
  channel: string;
  session_id: string;
  actor: string;
  command_text: string;
  status: string;
  response_summary?: string | null;
  reply_summary?: string | null;
  task_id?: string | null;
  created_at: string;
}

export interface NotificationRecord {
  id: string;
  category: string;
  priority: "low" | "normal" | "high" | "critical" | string;
  title: string;
  message: string;
  channels?: string[];
  channels_json?: string;
  delivered_channels?: string[];
  acknowledged: number;
  created_at: string;
}

export interface NotificationPreferences {
  quiet_start_hour: number | null;
  quiet_end_hour: number | null;
  muted_categories: string[];
  dedup_window_seconds: number;
}

export interface NetworkHistoryPoint {
  id: string | number;
  provider: string;
  connected: number;
  private_ip: string | null;
  hostname: string | null;
  connected_peers?: number;
  peers_connected?: number;
  event_note?: string | null;
  detail?: string | null;
  recorded_at: string;
}

export interface RemoteOverview {
  netbird: NetBirdStatus;
  tailscale: Record<string, unknown>;
  telegram: Record<string, unknown>;
  voice: VoiceStatus;
  devices: DeviceSessionRecord[];
  recent_commands: RemoteCommandRecord[];
  pending_approvals: ApprovalRequestRecord[];
  network_history: NetworkHistoryPoint[];
  notifications: NotificationRecord[];
  notification_preferences: NotificationPreferences;
}

export interface ConversationTurn {
  id?: string;
  session_id: string;
  role: "user" | "assistant" | "system";
  content: string;
  provider?: string | null;
  model?: string | null;
  created_at?: string;
}

export interface OrchestrationResponse {
  request_id: string;
  status: "completed" | "delegated_hermes" | "unconfigured" | "approval_required" | "cancelled" | "error";
  session_id: string;
  reply: string;
  route_used: string;
  provider: string | null;
  model: string | null;
  hermes_run_id: string | null;
  approval_id: string | null;
  executed_tools: string[];
  recalled_memory_ids: string[];
  metadata: Record<string, unknown>;
}

export interface VerificationOutcome {
  verified: boolean;
  method: string;
  evidence: string;
}

export interface TaskStepRecord {
  id: string;
  task_id: string;
  step_index: number;
  title: string;
  description: string;
  tool_name: string | null;
  tool_args: Record<string, unknown>;
  side_effect: string;
  timeout_seconds: number;
  max_retries: number;
  attempt_count: number;
  status: StepStatus;
  approval_id: string | null;
  output: Record<string, unknown> | null;
  verification: VerificationOutcome | null;
  error: string | null;
  started_at: string | null;
  completed_at: string | null;
}

export interface TaskVerificationReport {
  verified: boolean;
  checks_passed: number;
  checks_total: number;
  summary: string;
  step_outcomes: Array<Record<string, unknown>>;
}

export interface TaskRecord {
  id: string;
  goal: string;
  objective: string;
  session_id: string;
  status: TaskStatus;
  harness: string;
  hermes_run_id: string | null;
  plan_source: string;
  clarification_needed: boolean;
  clarification_question: string | null;
  recalled_memory_ids: string[];
  verification: TaskVerificationReport | null;
  result_summary: string | null;
  error: string | null;
  cancel_requested: boolean;
  steps: TaskStepRecord[];
  created_at: string;
  updated_at: string;
  completed_at: string | null;
}

export interface ToolSummary {
  name: string;
  description: string;
  category: string;
  risk_level: RiskLevel;
  permission_level: PermissionLevel;
  requires_approval: boolean;
  timeout_seconds: number;
  side_effect: string;
  verification_method: string;
  input_schema: Record<string, unknown>;
  output_schema: Record<string, unknown>;
}

export interface ApprovalRequestRecord {
  id: string;
  action: string;
  tool_name: string;
  risk_level: RiskLevel;
  arguments: Record<string, unknown>;
  reason: string;
  requested_by: string;
  status: ApprovalStatus;
  task_id: string | null;
  action_hash: string;
  owner_id: string | null;
  nonce: string;
  consumed_at: string | null;
  decision_by: string | null;
  decision_note?: string | null;
  created_at: string;
  expires_at: string;
  decided_at: string | null;
}

export interface MemoryRecord {
  id: string;
  content: string;
  key: string;
  namespace: string;
  tags: string[];
  importance: number;
  source_type: string;
  source_ref: string;
  confidence: number;
  user_confirmed: boolean;
  project_id: string | null;
  restricted: boolean;
  created_at: string;
  updated_at: string;
}

export interface MemorySearchResult {
  memory: MemoryRecord;
  score: number;
  match_reason?: string;
}

export interface UserPreference {
  key: string;
  value: unknown;
  category: string;
  confirmed: boolean;
  restricted: boolean;
  source_ref: string;
  updated_at: string;
}

export interface BackupInfo {
  filename: string;
  path: string;
  size_bytes: number;
  modified_at?: string;
  verified?: boolean;
  created_at?: string;
}

export interface ProjectRecord {
  id: string;
  name: string;
  root_path: string;
  deploy_url: string | null;
  allowed_commands: Record<string, string[]>;
  created_at: string;
  updated_at?: string;
}

export interface RepoAnalysis {
  project_id: string;
  root_path: string;
  languages: Record<string, number>;
  file_count: number;
  top_level_entries: string[];
  git_branch?: string | null;
  git_dirty?: boolean;
  test_frameworks?: string[];
  [key: string]: unknown;
}

export interface ScheduledJobRecord {
  id: string;
  name: string;
  prompt: string;
  tool_name: string | null;
  tool_args: Record<string, unknown>;
  cron_expr: string | null;
  interval_seconds: number | null;
  run_at: string | null;
  enabled: boolean;
  timezone: string;
  schedule_kind: string;
  timeout_seconds: number;
  max_retries: number;
  misfire_policy: string;
  notification_policy: string;
  in_flight: boolean;
  last_run_at: string | null;
  next_run_at: string | null;
  last_status: string | null;
  last_error: string | null;
  natural_language_source: string | null;
  requires_confirmation: boolean;
  created_at: string;
  updated_at: string;
}

export interface JobExecutionRecord {
  id: string;
  job_id: string;
  status: string;
  trigger_source: string;
  attempt_count: number;
  started_at: string;
  finished_at: string;
  duration_ms: number;
  condition_met: boolean | null;
  notified: boolean;
  missed_replay_skipped: boolean;
  error: string | null;
}

export interface AuditRecord {
  id: string;
  event_type: string;
  actor: string;
  subsystem: string;
  severity: string;
  summary: string;
  details: Record<string, unknown>;
  created_at: string;
}

export interface SecurityPosture {
  standard_user_execution: boolean;
  privileged_process: boolean;
  localhost_bound: boolean;
  api_token_configured: boolean;
  sensitive_egress_blocked: boolean;
  paid_models_allowed: boolean;
  api_rate_limit: { max_requests: number; window_seconds: number };
  tailscale: Record<string, unknown>;
  telegram: Record<string, unknown>;
}

export interface EventEnvelope {
  topic: string;
  source: string;
  timestamp: string;
  payload: Record<string, unknown>;
}
