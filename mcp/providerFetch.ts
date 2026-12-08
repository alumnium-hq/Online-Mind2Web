import fs from "node:fs";

type Fetch = (input: string | URL | Request, init?: RequestInit) => Promise<Response>;

/** Retry only Bedrock Converse transport failures, without rerunning browser actions. */
export function providerFetch(fetchRequest: Fetch, record: (entry: Record<string, unknown>) => void, retries = 2): Fetch {
  async function request(input: Parameters<Fetch>[0], init?: Parameters<Fetch>[1]): Promise<Response> {
    const url = input instanceof Request ? input.url : String(input);
    if (!/^https:\/\/bedrock-runtime\.[a-z0-9-]+\.amazonaws\.com\/model\/[^/]+\/converse(?:\?|$)/.test(url))
      return fetchRequest(input, init);
    for (let attempt = 0; ; attempt++) {
      // Node's ambient clone type omits Bun's textStream extension; the actual
      // clone is still a native Request in this Bun-only MCP entry point.
      const reusable = input instanceof Request ? input.clone() as Request : input;
      let response: Response;
      try {
        response = await fetchRequest(reusable, init);
      } catch (error) {
        if (init?.signal?.aborted || (input instanceof Request && input.signal.aborted)) throw error;
        record({ attempt: attempt + 1, kind: "transport_error", error: String(error), exhausted: attempt >= retries });
        if (attempt >= retries) throw error;
        await pause(1000 * 2 ** attempt, init?.signal ?? (input instanceof Request ? input.signal : undefined));
        continue;
      }
      if (response.status !== 429 && response.status < 500) return response;
      record({ attempt: attempt + 1, kind: "http_error", status: response.status,
        body: await response.clone().text(), exhausted: attempt >= retries });
      if (attempt >= retries) return response;
      await response.body?.cancel();
      await pause(1000 * 2 ** attempt, init?.signal ?? (input instanceof Request ? input.signal : undefined));
    }
  }
  return Object.assign(request, fetchRequest);
}

export function installProviderFetch(directory: string): void {
  globalThis.fetch = Object.assign(providerFetch(globalThis.fetch, (entry) => {
    fs.appendFileSync(`${directory}/provider-retries.jsonl`, JSON.stringify({ ...entry, at: new Date().toISOString() }) + "\n");
  }), globalThis.fetch);
}

function pause(milliseconds: number, signal: AbortSignal | null | undefined): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(signal.reason);
      return;
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", abort);
      resolve();
    }, milliseconds);
    function abort() {
      clearTimeout(timer);
      reject(signal?.reason);
    }
    signal?.addEventListener("abort", abort, { once: true });
  });
}
