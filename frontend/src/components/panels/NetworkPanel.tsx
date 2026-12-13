import { useState } from "react";
import {
  Activity,
  Bell,
  Bot,
  Check,
  Copy,
  GlobeLock,
  Laptop,
  Network,
  Radio,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Terminal,
  Trash2,
  Wifi,
} from "lucide-react";
import { ApiError, jarvisApi } from "@/lib/api";
import {
  Badge,
  Button,
  EmptyState,
  MetricTile,
  Panel,
  PanelHeader,
} from "@/components/ui/Primitives";
import { useJarvisStore } from "@/store/useJarvisStore";

export function NetworkPanel() {
  const {
    remoteOverview,
    detailedHealth,
    lastSyncAt,
    refreshRemoteOverview,
    refreshCore,
    ackNotification,
    setActiveModule,
  } = useJarvisStore();

  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [copiedUrl, setCopiedUrl] = useState(false);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const nb = remoteOverview?.netbird ?? detailedHealth?.checks.netbird;
  const tg = remoteOverview?.telegram ?? detailedHealth?.checks.telegram ?? {};
  const voice = remoteOverview?.voice ?? detailedHealth?.checks.voice;
  const devices = remoteOverview?.devices ?? [];
  const recentCommands = remoteOverview?.recent_commands ?? [];
  const pendingApprovals = remoteOverview?.pending_approvals ?? [];
  const networkHistory = remoteOverview?.network_history ?? [];
  const notifications = remoteOverview?.notifications ?? [];
  const prefs = remoteOverview?.notification_preferences;

  const [quietStart, setQuietStart] = useState<string>(
    prefs?.quiet_start_hour !== null && prefs?.quiet_start_hour !== undefined
      ? String(prefs.quiet_start_hour)
      : "23"
  );
  const [quietEnd, setQuietEnd] = useState<string>(
    prefs?.quiet_end_hour !== null && prefs?.quiet_end_hour !== undefined
      ? String(prefs.quiet_end_hour)
      : "7"
  );

  const accessUrl = nb?.access_url || "";

  const handleCopyUrl = async () => {
    if (!accessUrl) return;
    try {
      await navigator.clipboard.writeText(accessUrl);
      setCopiedUrl(true);
      setStatusMessage("Copied NetBird HTTPS URL to clipboard.");
      window.setTimeout(() => setCopiedUrl(false), 2000);
    } catch {
      setErrorMessage("Clipboard write blocked by browser permissions.");
    }
  };

  const handleRefreshNetBird = async () => {
    setBusyAction("refresh");
    setErrorMessage(null);
    setStatusMessage(null);
    try {
      const updated = await jarvisApi.refreshNetBird();
      await refreshRemoteOverview();
      setStatusMessage(
        updated.connected
          ? `NetBird online (${updated.private_ip || "-"} • ${updated.peers_connected}/${updated.peers_total} peers)`
          : `NetBird status refreshed: ${updated.error || "offline"}`
      );
    } catch (err) {
      setErrorMessage(err instanceof ApiError ? err.detail : "Failed to refresh NetBird.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleReconnectNetBird = async () => {
    setBusyAction("reconnect");
    setErrorMessage(null);
    setStatusMessage(null);
    try {
      const res = await jarvisApi.reconnectNetBird();
      await refreshRemoteOverview();
      const rc = res.return_code;
      setStatusMessage(
        rc === 0
          ? "NetBird reconnect completed cleanly."
          : `NetBird reconnect attempted (code ${String(rc ?? "n/a")}).`
      );
    } catch (err) {
      setErrorMessage(err instanceof ApiError ? err.detail : "NetBird reconnect failed.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleRevokeSession = async (sessionId: string) => {
    setBusyAction(`revoke:${sessionId}`);
    setErrorMessage(null);
    try {
      await jarvisApi.revokeDeviceSession(sessionId);
      await refreshRemoteOverview();
      setStatusMessage(`Revoked device session ${sessionId}.`);
    } catch (err) {
      setErrorMessage(err instanceof ApiError ? err.detail : "Failed to revoke device session.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleSavePrefs = async () => {
    setBusyAction("prefs");
    setErrorMessage(null);
    try {
      const qs = quietStart.trim() === "" ? null : Number(quietStart);
      const qe = quietEnd.trim() === "" ? null : Number(quietEnd);
      await jarvisApi.updateNotificationPreferences({
        quiet_start_hour: qs,
        quiet_end_hour: qe,
      });
      await refreshRemoteOverview();
      setStatusMessage("Updated notification quiet-hours preferences.");
    } catch (err) {
      setErrorMessage(err instanceof ApiError ? err.detail : "Failed to save preferences.");
    } finally {
      setBusyAction(null);
    }
  };

  const unreadNotifications = notifications.filter((n) => n.acknowledged === 0).length;

  return (
    <div className="space-y-4" data-testid="network-panel">
      {/* Top KPI strip strictly derived from backend telemetry */}
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <MetricTile
          label="NetBird Private Mesh"
          value={nb?.connected ? "CONNECTED" : nb?.enabled ? "RECONNECTING" : "DISABLED"}
          hint={`${nb?.private_ip || "No IP"} • ${nb?.hostname || nb?.fqdn || "localhost"}`}
          accent={nb?.connected ? "emerald" : nb?.enabled ? "amber" : "slate"}
          icon={<Network className="h-4 w-4" />}
        />

        <MetricTile
          label="Connected Peers & Latency"
          value={`${nb?.peers_connected ?? 0} / ${nb?.peers_total ?? 0}`}
          hint={
            nb?.avg_latency_ms !== null && nb?.avg_latency_ms !== undefined
              ? `Avg RTT ${nb.avg_latency_ms} ms`
              : "Latency telemetry unavailable"
          }
          accent="cyan"
          icon={<Wifi className="h-4 w-4" />}
        />

        <MetricTile
          label="Telegram & Live Voice"
          value={tg.connected ? "TG ONLINE" : tg.enabled ? "TGSTANDBY" : "LOCAL ONLY"}
          hint={`Voice ${voice?.state || "STANDBY"} • STT ${voice?.stt_backend || "faster_whisper"}`}
          accent={tg.connected ? "emerald" : "cyan"}
          icon={<Radio className="h-4 w-4" />}
        />

        <MetricTile
          label="Authorized Sessions"
          value={String(devices.filter((d) => d.revoked === 0).length)}
          hint={`Unread alerts: ${unreadNotifications} • Pending approvals: ${pendingApprovals.length}`}
          accent={pendingApprovals.length > 0 ? "amber" : "emerald"}
          icon={<Laptop className="h-4 w-4" />}
        />
      </div>

      {statusMessage && (
        <div className="rounded-lg border border-cyan-500/35 bg-cyan-950/30 px-4 py-2 text-xs text-cyan-200">
          {statusMessage}
        </div>
      )}
      {errorMessage && (
        <div className="rounded-lg border border-rose-500/35 bg-rose-950/35 px-4 py-2 text-xs text-rose-200">
          {errorMessage}
        </div>
      )}

      {/* Primary NetBird & Remote Access Control Card */}
      <Panel>
        <PanelHeader
          title="NetBird Connectivity & Private URL"
          subtitle={`Last health sync: ${nb?.last_checked_at || lastSyncAt || "pending"}`}
          icon={<GlobeLock className="h-4 w-4" />}
          action={
            <div className="flex flex-wrap items-center gap-2">
              <Button
                size="sm"
                variant="secondary"
                disabled={busyAction !== null}
                onClick={() => void handleRefreshNetBird()}
              >
                <RefreshCw className={busyAction === "refresh" ? "h-3.5 w-3.5 animate-spin" : "h-3.5 w-3.5"} />
                Run Diagnostics
              </Button>
              <Button
                size="sm"
                variant="primary"
                disabled={busyAction !== null}
                onClick={() => void handleReconnectNetBird()}
              >
                <Activity className="h-3.5 w-3.5" />
                Reconnect Mesh
              </Button>
            </div>
          }
        />

        <div className="grid gap-4 p-5 lg:grid-cols-2">
          <div className="space-y-3 rounded-lg border border-slate-800/80 bg-[#070b12] p-4 text-xs">
            <div className="flex items-center justify-between">
              <span className="text-slate-400">Private IPv4 / CIDR</span>
              <span className="font-mono text-slate-100">{nb?.private_cidr || nb?.private_ip || "Not assigned"}</span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-slate-400">Device Hostname / FQDN</span>
              <span className="font-mono text-cyan-300">{nb?.fqdn || nb?.hostname || "Not reported"}</span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-slate-400">Management / Signal</span>
              <div className="flex gap-1.5">
                <Badge variant={nb?.management_connected ? "emerald" : "slate"}>
                  MGMT {nb?.management_connected ? "UP" : "DOWN"}
                </Badge>
                <Badge variant={nb?.signal_connected ? "emerald" : "slate"}>
                  SIGNAL {nb?.signal_connected ? "UP" : "DOWN"}
                </Badge>
              </div>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-slate-400">Internal Service Bind</span>
              <span className="font-mono text-emerald-300">127.0.0.1 (Loopback Isolated)</span>
            </div>
            <div className="pt-1">
              <div className="mb-1 text-[11px] text-slate-400 uppercase tracking-wider">
                Secure HTTPS / WSS Remote URL
              </div>
              <div className="flex items-center gap-2">
                <code className="flex-1 truncate rounded border border-slate-800 bg-slate-950 px-2.5 py-1.5 font-mono text-xs text-cyan-200">
                  {accessUrl || "Connect NetBird or set NETBIRD_ENABLED=true"}
                </code>
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={!accessUrl}
                  onClick={() => void handleCopyUrl()}
                  data-testid="copy-remote-url-btn"
                >
                  {copiedUrl ? <Check className="h-3.5 w-3.5 text-emerald-400" /> : <Copy className="h-3.5 w-3.5" />}
                  {copiedUrl ? "Copied" : "Copy URL"}
                </Button>
              </div>
            </div>
            {nb?.error && (
              <div className="rounded border border-amber-500/30 bg-amber-950/30 px-2.5 py-1.5 text-[11px] text-amber-200">
                Diagnostic Note: {nb.error}
              </div>
            )}
          </div>

          {/* NetBird Peer Table */}
          <div className="rounded-lg border border-slate-800/80 bg-[#070b12] p-4">
            <div className="mb-2.5 flex items-center justify-between">
              <span className="text-xs font-semibold tracking-wider text-slate-300 uppercase">
                Connected NetBird Peers ({nb?.peers?.length ?? 0})
              </span>
              <Badge variant={nb?.cli_available ? "cyan" : "amber"}>
                {nb?.cli_available ? "CLI DETECTED" : "CLI ABSENT"}
              </Badge>
            </div>
            {!nb?.peers || nb.peers.length === 0 ? (
              <EmptyState
                title="No NetBird Peers Connected"
                description="Run scripts/setup_netbird.ps1 (Windows) or scripts/setup_netbird.sh (MacBook) to join the private mesh."
                icon={<Network className="h-5 w-5" />}
              />
            ) : (
              <div className="max-h-56 overflow-y-auto">
                <table className="w-full text-left text-xs">
                  <thead>
                    <tr className="border-b border-slate-800 text-[11px] text-slate-400 uppercase">
                      <th className="py-1.5 pr-2">Peer</th>
                      <th className="py-1.5 pr-2">NetBird IP</th>
                      <th className="py-1.5 pr-2">Link</th>
                      <th className="py-1.5 text-right">RTT</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/60">
                    {nb.peers.map((peer) => (
                      <tr key={`${peer.fqdn}-${peer.ip}`}>
                        <td className="py-1.5 pr-2 font-medium text-slate-200">
                          {peer.fqdn || "peer"}
                          <span className="ml-1.5 text-[10px] text-slate-500">{peer.status}</span>
                        </td>
                        <td className="py-1.5 pr-2 font-mono text-slate-300">{peer.ip}</td>
                        <td className="py-1.5 pr-2">
                          <Badge variant={peer.connection_type === "P2P" ? "emerald" : "amber"}>
                            {peer.connection_type}
                          </Badge>
                        </td>
                        <td className="py-1.5 text-right font-mono text-slate-300">
                          {peer.latency_ms !== null && peer.latency_ms !== undefined
                            ? `${peer.latency_ms} ms`
                            : "-"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </div>
      </Panel>

      {/* Active Device Sessions & Security Approvals */}
      <div className="grid gap-4 lg:grid-cols-2">
        <Panel>
          <PanelHeader
            title="Authorized Device Sessions"
            subtitle="Authenticated web, mobile, and voice clients tracked by Unified Gateway"
            icon={<Laptop className="h-4 w-4" />}
          />
          <div className="p-4">
            {devices.length === 0 ? (
              <EmptyState
                title="No Recorded Device Sessions"
                description="Sign in from your MacBook, iPhone, or Windows browser to view and manage active sessions."
                icon={<ShieldCheck className="h-5 w-5" />}
              />
            ) : (
              <div className="space-y-2.5 max-h-72 overflow-y-auto">
                {devices.map((dev) => (
                  <div
                    key={dev.session_id}
                    className="flex items-start justify-between gap-3 rounded-lg border border-slate-800/80 bg-[#070b12] p-3 text-xs"
                  >
                    <div className="min-w-0 space-y-1">
                      <div className="flex items-center gap-2">
                        <span className="font-semibold text-slate-100">{dev.device_name}</span>
                        <Badge variant={dev.revoked ? "rose" : "emerald"}>
                          {dev.revoked ? "REVOKED" : dev.channel}
                        </Badge>
                      </div>
                      <div className="font-mono text-[11px] text-slate-400">
                        IP: {dev.remote_ip || dev.netbird_ip || dev.client_ip || "-"} • Client:{" "}
                        {dev.user_identity || dev.device_type || "owner"}
                      </div>
                      <div className="truncate text-[11px] text-slate-500">
                        Last Seen: {dev.last_seen_at}
                        {dev.last_command ? ` • Last: ${dev.last_command}` : ""}
                      </div>
                    </div>
                    {!dev.revoked && (
                      <Button
                        size="sm"
                        variant="danger"
                        disabled={busyAction !== null}
                        onClick={() => void handleRevokeSession(dev.session_id)}
                        data-testid={`revoke-session-${dev.session_id}`}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                        Revoke
                      </Button>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        </Panel>

        {/* Proactive Notifications & Quiet Hours */}
        <Panel>
          <PanelHeader
            title="Proactive Notifications & Quiet Hours"
            subtitle="Deduplicated alerts delivered via Dashboard WebSocket and Telegram"
            icon={<Bell className="h-4 w-4" />}
            action={
              <div className="flex items-center gap-1.5 text-xs">
                <input
                  type="number"
                  min={0}
                  max={23}
                  value={quietStart}
                  onChange={(e) => setQuietStart(e.target.value)}
                  className="w-12 rounded border border-slate-700 bg-slate-900 px-1.5 py-1 text-center font-mono text-xs text-slate-200"
                  aria-label="Quiet start hour"
                />
                <span className="text-slate-500">–</span>
                <input
                  type="number"
                  min={0}
                  max={23}
                  value={quietEnd}
                  onChange={(e) => setQuietEnd(e.target.value)}
                  className="w-12 rounded border border-slate-700 bg-slate-900 px-1.5 py-1 text-center font-mono text-xs text-slate-200"
                  aria-label="Quiet end hour"
                />
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={busyAction !== null}
                  onClick={() => void handleSavePrefs()}
                >
                  Save Quiet
                </Button>
              </div>
            }
          />
          <div className="p-4">
            {notifications.length === 0 ? (
              <EmptyState
                title="No Alerts Recorded"
                description="System health warnings, provider outages, approvals, and task completions appear here."
                icon={<Bell className="h-5 w-5" />}
              />
            ) : (
              <div className="space-y-2 max-h-72 overflow-y-auto">
                {notifications.map((n) => (
                  <div
                    key={n.id}
                    className="flex items-start justify-between gap-2 rounded-lg border border-slate-800/80 bg-[#070b12] px-3 py-2 text-xs"
                  >
                    <div className="min-w-0">
                      <div className="flex items-center gap-1.5">
                        <Badge
                          variant={
                            n.priority === "critical" || n.priority === "high"
                              ? "rose"
                              : n.priority === "normal"
                                ? "cyan"
                                : "slate"
                          }
                        >
                          {n.priority}
                        </Badge>
                        <span className="font-semibold text-slate-200">{n.title}</span>
                      </div>
                      <p className="mt-1 text-slate-400">{n.message}</p>
                    </div>
                    {!n.acknowledged && (
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() => void ackNotification(n.id)}
                      >
                        Ack
                      </Button>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        </Panel>
      </div>

      {/* Recent Remote Commands + Connection History + Pending Approvals */}
      <div className="grid gap-4 lg:grid-cols-2">
        <Panel>
          <PanelHeader
            title="Recent Cross-Device Commands"
            subtitle="Unified Gateway command trace with replay deduplication"
            icon={<Terminal className="h-4 w-4" />}
          />
          <div className="p-4">
            {recentCommands.length === 0 ? (
              <EmptyState
                title="No Remote Commands Logged Yet"
                description="Commands sent from Telegram, MacBook, iPhone, or Remote Voice appear here."
                icon={<Bot className="h-5 w-5" />}
              />
            ) : (
              <div className="space-y-2 max-h-64 overflow-y-auto">
                {recentCommands.map((cmd) => (
                  <div
                    key={cmd.id}
                    className="rounded-lg border border-slate-800/80 bg-[#070b12] px-3 py-2 text-xs"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <Badge variant="cyan">{cmd.channel}</Badge>
                        <span className="font-mono text-[11px] text-slate-400">{cmd.session_id}</span>
                      </div>
                      <Badge variant={cmd.status === "completed" ? "emerald" : "amber"}>
                        {cmd.status}
                      </Badge>
                    </div>
                    <div className="mt-1 text-slate-200">{cmd.command_text}</div>
                    {(cmd.response_summary || cmd.reply_summary) && (
                      <div className="mt-0.5 truncate text-[11px] text-slate-400">
                        Reply: {cmd.response_summary || cmd.reply_summary}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        </Panel>

        <Panel>
          <PanelHeader
            title="Connection History & Pending Approvals"
            subtitle={`NetBird telemetry snapshots (${networkHistory.length}) • Pending approvals (${pendingApprovals.length})`}
            icon={<ShieldAlert className="h-4 w-4" />}
            action={
              <Button
                size="sm"
                variant="secondary"
                onClick={() => setActiveModule("approvals")}
              >
                Open Approvals
              </Button>
            }
          />
          <div className="space-y-3 p-4 text-xs">
            {pendingApprovals.length > 0 && (
              <div className="rounded-lg border border-amber-500/35 bg-amber-950/30 p-3">
                <div className="font-semibold text-amber-200">
                  {pendingApprovals.length} Pending Action Approval(s)
                </div>
                {pendingApprovals.slice(0, 3).map((apr) => (
                  <div key={apr.id} className="mt-1 flex items-center justify-between text-amber-100/90">
                    <span className="truncate">
                      [{apr.risk_level}] {apr.tool_name} ({apr.id})
                    </span>
                    <Button
                      size="sm"
                      variant="secondary"
                      onClick={() => void refreshCore()}
                    >
                      Refresh
                    </Button>
                  </div>
                ))}
              </div>
            )}

            {networkHistory.length === 0 ? (
              <EmptyState
                title="No Connection History Yet"
                description="NetBird state changes and periodic connectivity health checks are recorded automatically."
                icon={<Activity className="h-5 w-5" />}
              />
            ) : (
              <div className="space-y-1.5 max-h-52 overflow-y-auto">
                {networkHistory.slice(0, 12).map((pt) => (
                  <div
                    key={pt.id}
                    className="flex items-center justify-between rounded border border-slate-800/70 bg-[#070b12] px-3 py-1.5"
                  >
                    <div className="flex items-center gap-2">
                      <Badge variant={pt.connected ? "emerald" : "rose"}>
                        {pt.connected ? "ONLINE" : "DOWN"}
                      </Badge>
                      <span className="text-slate-300">
                        {pt.private_ip || "-"} • {pt.connected_peers ?? pt.peers_connected ?? 0} peers
                      </span>
                    </div>
                    <span className="font-mono text-[11px] text-slate-500">{pt.recorded_at}</span>
                  </div>
                ))}
              </div>
            )}
          </div>
        </Panel>
      </div>
    </div>
  );
}
