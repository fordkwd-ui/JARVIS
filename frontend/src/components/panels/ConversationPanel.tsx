import { useEffect, useRef, useState, type FormEvent } from "react";
import { Bot, Cpu, Send, ShieldAlert, Square, User, Wrench } from "lucide-react";
import { ApiError, jarvisApi } from "@/lib/api";
import { Badge, Button, EmptyState, Panel, PanelHeader } from "@/components/ui/Primitives";
import { useJarvisStore } from "@/store/useJarvisStore";

interface ChatBubble {
  id: string;
  role: "user" | "assistant" | "system";
  content: string;
  provider?: string | null;
  model?: string | null;
  tools?: string[];
  approvalId?: string | null;
  streaming?: boolean;
}

export function ConversationPanel() {
  const { providers, setActiveModule, refreshCore } = useJarvisStore();
  const [sessionId, setSessionId] = useState("dashboard-main");
  const [route, setRoute] = useState<"auto" | "cloud_ai" | "hermes">("auto");
  const [preferredProvider, setPreferredProvider] = useState("");
  const [enableTools, setEnableTools] = useState(true);
  const [input, setInput] = useState("");
  const [messages, setMessages] = useState<ChatBubble[]>([]);
  const [activeRequestId, setActiveRequestId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  const loadHistory = async (sid: string) => {
    try {
      const turns = await jarvisApi.getSessionHistory(sid, 40);
      setMessages(
        turns.map((t, idx) => ({
          id: t.id || `hist-${idx}`,
          role: t.role,
          content: t.content,
          provider: t.provider,
          model: t.model,
        }))
      );
    } catch {
      // Fresh session has no turns yet.
    }
  };

  useEffect(() => {
    void loadHistory(sessionId);
  }, [sessionId]);

  const handleCancel = async () => {
    abortRef.current?.abort();
    if (activeRequestId) {
      try {
        await jarvisApi.cancelChat(activeRequestId);
      } catch {
        // Ignore cancel race if already finished.
      }
    }
    setActiveRequestId(null);
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const prompt = input.trim();
    if (!prompt || activeRequestId) return;

    setInput("");
    setError(null);
    const reqId = `req_${Date.now().toString(36)}`;
    const assistantMsgId = `asst_${reqId}`;

    setMessages((prev) => [
      ...prev,
      { id: `usr_${reqId}`, role: "user", content: prompt },
      { id: assistantMsgId, role: "assistant", content: "", streaming: true },
    ]);
    setActiveRequestId(reqId);

    const controller = new AbortController();
    abortRef.current = controller;

    try {
      const payload = {
        request_id: reqId,
        message: prompt,
        session_id: sessionId,
        route,
        preferred_provider: preferredProvider || null,
        enable_tools: enableTools,
      };
      // Tool calling and Hermes delegation execute via POST /api/v1/chat;
      // direct Cloud AI chat streams deltas over SSE /api/v1/chat/stream.
      if (enableTools || route === "hermes") {
        const res = await jarvisApi.sendChat(payload);
        setMessages((prev) =>
          prev.map((m) =>
            m.id === assistantMsgId
              ? {
                  ...m,
                  content: res.reply,
                  provider: res.provider,
                  model: res.model,
                  tools: res.executed_tools,
                  approvalId: res.approval_id,
                  streaming: false,
                }
              : m
          )
        );
      } else {
        await jarvisApi.streamChat(
          payload,
          (eventName, data) => {
            if (eventName === "chat.delta" || eventName === "token" || eventName === "chunk") {
              const delta = String(data.delta || data.delta_text || data.text || "");
              setMessages((prev) =>
                prev.map((m) =>
                  m.id === assistantMsgId
                    ? {
                        ...m,
                        content: m.content + delta,
                        provider: (data.provider as string | null) ?? m.provider,
                        model: (data.model as string | null) ?? m.model,
                      }
                    : m
                )
              );
            } else if (
              eventName === "chat.completed" ||
              eventName === "done" ||
              eventName === "completed" ||
              eventName === "response"
            ) {
              const fullReply = data.reply ? String(data.reply) : undefined;
              setMessages((prev) =>
                prev.map((m) =>
                  m.id === assistantMsgId
                    ? {
                        ...m,
                        content: fullReply ?? m.content,
                        provider: (data.provider as string | null) ?? m.provider,
                        model: (data.model as string | null) ?? m.model,
                        tools: Array.isArray(data.executed_tools)
                          ? (data.executed_tools as string[])
                          : m.tools,
                        approvalId: (data.approval_id as string | null) ?? m.approvalId,
                        streaming: false,
                      }
                    : m
                )
              );
            } else if (eventName === "chat.error" || eventName === "error") {
              setError(String(data.detail || data.error || "Streaming error."));
            }
          },
          controller.signal
        );
      }
      setMessages((prev) =>
        prev.map((m) => (m.id === assistantMsgId ? { ...m, streaming: false } : m))
      );
      await refreshCore();
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        // Fallback once to standard /chat if SSE frame didn't finish cleanly
        setError(err instanceof ApiError ? err.detail : "Chat request failed.");
      }
      setMessages((prev) =>
        prev.map((m) =>
          m.id === assistantMsgId
            ? { ...m, streaming: false, content: m.content || "[Request cancelled or interrupted]" }
            : m
        )
      );
    } finally {
      abortRef.current = null;
      setActiveRequestId(null);
    }
  };

  return (
    <Panel className="flex h-[calc(100vh-8.5rem)] flex-col overflow-hidden">
      <PanelHeader
        title="Live Conversation Interface"
        subtitle="Orchestrated cloud reasoning with FTS5 memory recall and central permission enforcement"
        icon={<Bot className="h-4 w-4" />}
        action={
          <div className="flex flex-wrap items-center gap-2">
            <select
              value={route}
              onChange={(e) => setRoute(e.target.value as "auto" | "cloud_ai" | "hermes")}
              className="rounded-lg border border-slate-700 bg-[#070b12] px-2.5 py-1 text-xs text-slate-200"
              aria-label="Orchestration route"
            >
              <option value="auto">Route: Auto</option>
              <option value="cloud_ai">Route: Cloud AI</option>
              <option value="hermes">Route: Hermes</option>
            </select>

            <select
              value={preferredProvider}
              onChange={(e) => setPreferredProvider(e.target.value)}
              className="rounded-lg border border-slate-700 bg-[#070b12] px-2.5 py-1 text-xs text-slate-200"
              aria-label="Preferred AI provider"
            >
              <option value="">Provider: Auto Failover</option>
              {providers.map((p) => (
                <option key={p.name} value={p.name}>
                  {p.name} {p.configured ? "" : "(unconfigured)"}
                </option>
              ))}
            </select>

            <label className="flex items-center gap-1.5 text-xs text-slate-300">
              <input
                type="checkbox"
                checked={enableTools}
                onChange={(e) => setEnableTools(e.target.checked)}
                className="accent-cyan-400"
              />
              Tools
            </label>

            <input
              type="text"
              value={sessionId}
              onChange={(e) => setSessionId(e.target.value)}
              className="w-32 rounded-lg border border-slate-700 bg-[#070b12] px-2.5 py-1 font-mono text-xs text-slate-200"
              aria-label="Session ID"
            />
          </div>
        }
      />

      <div className="flex-1 space-y-3 overflow-y-auto p-5">
        {messages.length === 0 ? (
          <EmptyState
            title="Start a live JARVIS session"
            description="Messages stream over SSE from /api/v1/chat/stream, recall personal memory via SQLite FTS5, and invoke tools safely through the central Permission Engine."
            icon={<Bot className="h-8 w-8" />}
          />
        ) : (
          messages.map((msg) => (
            <div
              key={msg.id}
              className={`flex gap-3 ${msg.role === "user" ? "justify-end" : "justify-start"}`}
            >
              <div
                className={`max-w-3xl rounded-xl border px-4 py-3 text-sm leading-relaxed ${
                  msg.role === "user"
                    ? "border-cyan-500/35 bg-cyan-950/30 text-slate-100"
                    : "border-slate-800 bg-[#070b12] text-slate-200"
                }`}
              >
                <div className="mb-1.5 flex items-center gap-2 text-[11px] text-slate-400">
                  {msg.role === "user" ? (
                    <User className="h-3.5 w-3.5 text-cyan-400" />
                  ) : (
                    <Cpu className="h-3.5 w-3.5 text-emerald-400" />
                  )}
                  <span className="font-mono uppercase">{msg.role}</span>
                  {msg.provider && (
                    <Badge variant="slate">
                      {msg.provider}
                      {msg.model ? ` / ${msg.model}` : ""}
                    </Badge>
                  )}
                  {msg.streaming && <Badge variant="cyan">STREAMING</Badge>}
                </div>

                <div className="whitespace-pre-wrap">{msg.content || (msg.streaming ? "..." : "")}</div>

                {msg.tools && msg.tools.length > 0 && (
                  <div className="mt-2 flex flex-wrap gap-1.5">
                    {msg.tools.map((t) => (
                      <Badge key={t} variant="cyan">
                        <Wrench className="h-3 w-3" />
                        {t}
                      </Badge>
                    ))}
                  </div>
                )}

                {msg.approvalId && (
                  <div className="mt-2">
                    <Button
                      size="sm"
                      variant="secondary"
                      onClick={() => setActiveModule("approvals")}
                    >
                      <ShieldAlert className="h-3.5 w-3.5 text-amber-400" />
                      Review Approval ({msg.approvalId})
                    </Button>
                  </div>
                )}
              </div>
            </div>
          ))
        )}
      </div>

      {error && (
        <div className="mx-5 mb-2 rounded-lg border border-rose-500/40 bg-rose-950/40 px-3 py-2 text-xs text-rose-200">
          {error}
        </div>
      )}

      <form onSubmit={handleSubmit} className="border-t border-slate-800/80 bg-[#0a101b] p-4">
        <div className="flex gap-2">
          <input
            type="text"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder="Issue instruction, question, or multi-step objective..."
            disabled={Boolean(activeRequestId)}
            className="flex-1 rounded-lg border border-slate-700 bg-[#070b12] px-4 py-2.5 text-sm text-slate-100 placeholder:text-slate-500 focus:border-cyan-400 focus:outline-none"
          />
          {activeRequestId ? (
            <Button type="button" variant="danger" onClick={() => void handleCancel()}>
              <Square className="h-4 w-4" />
              Cancel
            </Button>
          ) : (
            <Button type="submit" variant="primary" disabled={!input.trim()}>
              <Send className="h-4 w-4" />
              Send
            </Button>
          )}
        </div>
      </form>
    </Panel>
  );
}
