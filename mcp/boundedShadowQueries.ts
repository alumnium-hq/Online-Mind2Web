import z from "../../../packages/typescript/node_modules/zod/index.js";

const TARGETS = z.array(z.object({ id: z.string(), type: z.string(), webSocketDebuggerUrl: z.string().optional() }));
const MESSAGE = z.object({ id: z.number().optional(), result: z.unknown().optional(), error: z.object({ message: z.string() }).optional() });
const DOCUMENT = z.object({ nodes: z.array(z.object({ nodeId: z.number(), backendNodeId: z.number() })) });
const QUERY = z.object({ nodeId: z.number() });

interface Pending {
  resolve(value: unknown): void;
  reject(error: Error): void;
  timer: ReturnType<typeof setTimeout>;
}

export class ShadowQueryConnection {
  #socket: WebSocket;
  #counter = 0;
  #pending = new Map<number, Pending>();

  constructor(socket: WebSocket) {
    this.#socket = socket;
    socket.addEventListener("message", (event) => {
      const message = MESSAGE.parse(JSON.parse(String(event.data)));
      if (!message.id) return;
      const pending = this.#pending.get(message.id);
      if (!pending) return;
      this.#pending.delete(message.id);
      clearTimeout(pending.timer);
      if (message.error) pending.reject(new Error(message.error.message));
      else pending.resolve(message.result);
    });
    socket.addEventListener("close", () => this.close());
    socket.addEventListener("error", () => this.close());
  }

  static async connect(address: string, handle: string): Promise<ShadowQueryConnection> {
    const response = await fetch(`http://${address}/json/list`, { signal: AbortSignal.timeout(2000) });
    const targets = TARGETS.parse(await response.json());
    const target = targets.find((value) => value.id === handle.replace(/^CDwindow-/, "") && value.type === "page");
    if (!target?.webSocketDebuggerUrl) throw new Error("Shadow query page target unavailable");
    const socket = new WebSocket(target.webSocketDebuggerUrl);
    try {
      await new Promise<void>((resolve, reject) => {
        const timeout = setTimeout(() => reject(new Error("Shadow query connection timeout")), 2000);
        socket.addEventListener("open", () => { clearTimeout(timeout); resolve(); }, { once: true });
        socket.addEventListener("error", () => { clearTimeout(timeout); reject(new Error("Shadow query connection failed")); }, { once: true });
      });
      return new ShadowQueryConnection(socket);
    } catch (error) {
      socket.close();
      throw error;
    }
  }

  send(command: string, parameters: object, timeoutMs = 2000): Promise<unknown> {
    const id = ++this.#counter;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.#pending.delete(id);
        reject(new Error(`Shadow query timeout: ${command}`));
      }, timeoutMs);
      this.#pending.set(id, { resolve, reject, timer });
      try {
        this.#socket.send(JSON.stringify({ id, method: command, params: parameters }));
      } catch (error) {
        clearTimeout(timer);
        this.#pending.delete(id);
        reject(error);
      }
    });
  }

  close(): void {
    for (const pending of this.#pending.values()) {
      clearTimeout(pending.timer);
      pending.reject(new Error("Shadow query connection closed"));
    }
    this.#pending.clear();
    if (this.#socket.readyState < WebSocket.CLOSING) this.#socket.close();
  }
}

/** Bound optional shadow refinements without queueing a stuck ChromeDriver request. */
export function installBoundedShadowQueries(
  driver: { sendAndGetDevToolsCommand(command: string, parameters: object): Promise<unknown> },
  connect: () => Promise<ShadowQueryConnection>,
  observe: (stage: string, details: Record<string, unknown>) => void,
): () => void {
  const original = driver.sendAndGetDevToolsCommand.bind(driver);
  let connection: Promise<ShadowQueryConnection> | undefined;
  let deadline = 0;
  let failed = false;
  let backendIds: Record<number, number> = {};
  function closeConnection() {
    void connection?.then((value) => value.close(), () => {});
    connection = undefined;
  }
  driver.sendAndGetDevToolsCommand = async function (command, parameters) {
    if (command === "DOM.getFlattenedDocument") {
      closeConnection();
      const result = await original(command, parameters);
      backendIds = Object.fromEntries(DOCUMENT.parse(result).nodes.map((node) => [node.nodeId, node.backendNodeId]));
      deadline = 0;
      failed = false;
      return result;
    }
    if (command !== "Accessibility.queryAXTree") return original(command, parameters);
    deadline ||= performance.now() + 10_000;
    if (failed || performance.now() >= deadline) throw new Error("Shadow query budget exhausted");
    // Frontend DOM IDs belong to ChromeDriver's CDP connection. Backend IDs
    // identify the same node on the independent, bounded connection.
    const backendNodeId = backendIds[QUERY.parse(parameters).nodeId];
    if (!backendNodeId) throw new Error("Shadow query DOM node unavailable");
    try {
      connection ??= connect();
      return await (await connection).send(command, { backendNodeId }, Math.max(1, Math.min(2000, deadline - performance.now())));
    } catch (error) {
      failed = true;
      observe("shadow-query-incomplete", { parameters, error: String(error), fullAccessibilityTreePreserved: true });
      throw error;
    }
  };
  return closeConnection;
}
