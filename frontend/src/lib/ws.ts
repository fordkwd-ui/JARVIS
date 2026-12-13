import type { EventEnvelope } from "@/types/jarvis";

export type WsConnectionState = "disconnected" | "connecting" | "connected" | "reconnecting";

export class JarvisWebSocketClient {
  private ws: WebSocket | null = null;
  private reconnectTimer: number | null = null;
  private heartbeatTimer: number | null = null;
  private attempt = 0;
  private intentionallyClosed = false;

  private readonly onEvent: (event: EventEnvelope) => void;
  private readonly onState: (state: WsConnectionState) => void;
  private readonly getToken: () => string;

  constructor(opts: {
    onEvent: (event: EventEnvelope) => void;
    onState: (state: WsConnectionState) => void;
    getToken: () => string;
  }) {
    this.onEvent = opts.onEvent;
    this.onState = opts.onState;
    this.getToken = opts.getToken;
  }

  connect(): void {
    this.intentionallyClosed = false;
    this.openSocket();
  }

  disconnect(): void {
    this.intentionallyClosed = true;
    this.clearTimers();
    if (this.ws) {
      this.ws.close(1000, "Client shutdown");
      this.ws = null;
    }
    this.onState("disconnected");
  }

  private clearTimers(): void {
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.heartbeatTimer !== null) {
      window.clearInterval(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
  }

  private openSocket(): void {
    if (this.intentionallyClosed) return;
    if (this.ws && (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING)) {
      return;
    }
    this.onState(this.attempt > 0 ? "reconnecting" : "connecting");

    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const token = this.getToken();
    const qs = token ? `?token=${encodeURIComponent(token)}` : "";
    const url = `${proto}//${window.location.host}/ws/events${qs}`;

    try {
      const socket = new WebSocket(url);
      this.ws = socket;

      socket.onopen = () => {
        this.attempt = 0;
        this.onState("connected");
        this.heartbeatTimer = window.setInterval(() => {
          if (socket.readyState === WebSocket.OPEN) {
            socket.send("ping");
          }
        }, 25000);
      };

      socket.onmessage = (msg) => {
        try {
          const parsed = JSON.parse(String(msg.data)) as EventEnvelope;
          if (parsed && parsed.topic) {
            this.onEvent(parsed);
          }
        } catch {
          // Ignore malformed frames cleanly.
        }
      };

      socket.onclose = () => {
        this.clearTimers();
        this.ws = null;
        if (!this.intentionallyClosed) {
          this.scheduleReconnect();
        }
      };

      socket.onerror = () => {
        socket.close();
      };
    } catch {
      this.scheduleReconnect();
    }
  }

  private scheduleReconnect(): void {
    this.onState("reconnecting");
    this.attempt += 1;
    const delayMs = Math.min(20000, 1000 * 2 ** Math.min(this.attempt - 1, 4));
    this.reconnectTimer = window.setTimeout(() => {
      this.openSocket();
    }, delayMs);
  }
}
