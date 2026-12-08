import { AsyncLocalStorage } from "node:async_hooks";
import fs from "node:fs";
import path from "node:path";
import { isDeepStrictEqual } from "node:util";
import z from "../../../packages/typescript/node_modules/zod/index.js";

const Policy = z.object({
  capabilities: z.record(z.string(), z.unknown()),
  environment: z.record(z.string(), z.string()),
  maxActions: z.number().int().positive(),
});

export interface CaptureDriver {
  url(): Promise<string>;
  screenshot(): Promise<string>;
  viewportScreenshot?(): Promise<string>;
  settle(): Promise<boolean>;
}

interface CallContext {
  id: string;
  screenshot?: string;
  settled?: boolean;
}

/** Capture one state per MCP call; actions come from the controller transcript. */
export class SessionRecorder {
  #context = new AsyncLocalStorage<CallContext>();
  #active = new Set<Promise<unknown>>();
  #queue: Promise<void> = Promise.resolve();
  #policy: z.infer<typeof Policy>;
  #root: string;
  #directory: string | undefined;
  #driver: CaptureDriver | undefined;
  #driverId: string | undefined;
  #call = 0;
  #step = 0;
  #actions = 0;
  #previous: string | null = null;
  #started = false;
  #final = false;
  #busy = false;
  #stopping = false;
  #countWait: boolean;

  constructor(root: string, policy: unknown, { countWait = true } = {}) {
    this.#root = root;
    this.#policy = Policy.parse(policy);
    this.#countWait = countWait;
    fs.mkdirSync(root, { recursive: true });
    for (const [name, value] of Object.entries(this.#policy.environment)) {
      if (process.env[name] !== value)
        throw new Error(`CONFIGURATION_DRIFT: ${name} differs from session policy`);
    }
  }

  get stopping() {
    return this.#stopping;
  }

  attach(id: string, directory: string, driver: CaptureDriver) {
    if (this.#driver) throw new Error("CONFIGURATION_DRIFT: multiple browsers");
    this.#driverId = id;
    this.#directory = directory;
    this.#driver = driver;
    fs.mkdirSync(path.join(directory, "frames"), { recursive: true });
  }

  countAction() {
    if (this.#stopping) throw new Error("TASK_TIME_LIMIT: MCP is shutting down");
    if (this.#actions >= this.#policy.maxActions)
      throw new Error("TASK_ACTION_LIMIT: primitive browser action budget exhausted");
    this.#actions++;
    fs.writeFileSync(path.join(this.#root, "action-count.json"), JSON.stringify({
      primitive_actions: this.#actions, maximum: this.#policy.maxActions,
    }));
  }

  useScreenshot(id: string, filename: string, settled: boolean) {
    const context = this.#context.getStore();
    if (id === this.#driverId && context) {
      context.screenshot = filename;
      context.settled = settled;
    }
  }

  async run<T>(name: string, input: unknown, execute: () => Promise<T>): Promise<T> {
    // A tool that calls another recorded tool (a direct action returning the
    // fresh tree) is one MCP call: capture it once, for the outer call.
    if (this.#context.getStore()) return execute();
    if (this.#stopping) throw new Error("TASK_TIME_LIMIT: MCP is shutting down");
    const queued = this.#queue.then(() => this.#run(name, input, execute));
    this.#queue = queued.then(() => {}, () => {});
    this.#active.add(queued);
    try {
      return await queued;
    } finally {
      this.#active.delete(queued);
    }
  }

  async #run<T>(name: string, input: unknown, execute: () => Promise<T>): Promise<T> {
    const callId = String(++this.#call);
    this.#appendCall({ type: "started", name, input, callId });
    if (this.#busy || this.#stopping) {
      const error = this.#stopping ? "TASK_TIME_LIMIT: MCP is shutting down"
        : "CONFIGURATION_DRIFT: concurrent MCP calls are not permitted";
      this.#appendCall({ type: "failed", name, callId, error });
      throw new Error(error);
    }
    this.#busy = true;
    const active = this.#context.run({ id: callId }, async () => {
      try {
        if (name === "start") {
          const supplied = z.object({ capabilities: z.string() }).parse(input);
          if (this.#started || !isDeepStrictEqual(JSON.parse(supplied.capabilities), this.#policy.capabilities))
            throw new Error("CONFIGURATION_DRIFT: start must match the policy; one fresh browser only");
          this.#started = true;
          this.countAction(); // Initial navigation happens outside BaseTool.
        } else {
          const supplied = z.object({ id: z.string() }).parse(input);
          if (supplied.id !== this.#driverId)
            throw new Error("TASK_FAILURE: wrong or missing browser id; call start first and use its returned id");
          if (name === "stop" && z.object({ save_cache: z.boolean().optional() }).parse(input).save_cache)
            throw new Error("CONFIGURATION_DRIFT: reusable action caches are disabled");
          if (name === "wait" && this.#countWait) this.countAction();
        }
        let result: T;
        try {
          result = await execute();
        } catch (error) {
          if (name !== "start" && name !== "stop" && this.#driver && !this.#final)
            await this.#capture("action", name, "FAILED");
          throw error;
        }
        if (name === "start") await this.#capture("initial", name, "SUCCESS");
        else if (name !== "stop") await this.#capture("action", name, "SUCCESS");
        this.#appendCall({ type: "completed", name, callId });
        return result;
      } catch (error) {
        this.#appendCall({ type: "failed", name, callId, error: String(error) });
        throw error;
      }
    });
    try {
      return await active;
    } finally {
      this.#busy = false;
    }
  }

  async finish(id: string) {
    if (id === this.#driverId && !this.#final) {
      await this.#capture("final", "stop", "SUCCESS", true);
      this.#final = true;
    }
  }

  async drain() {
    this.#stopping = true;
    await Promise.allSettled(this.#active);
  }

  async #capture(kind: string, name: string, status: string, fresh = false) {
    const driver = this.#driver;
    const directory = this.#directory;
    if (!driver || !directory) throw new Error("INVALID_ARTIFACT: no browser to capture");
    const context = this.#context.getStore();
    const step = this.#step++;
    let filename = fresh ? undefined : context?.screenshot;
    let settled = context?.settled;
    try {
      if (!filename) {
        settled = await driver.settle();
        filename = path.join(directory, "frames", `${String(step).padStart(4, "0")}.png`);
        fs.writeFileSync(filename, Buffer.from(await driver.screenshot(), "base64"), { flag: "wx" });
      }
      const png = fs.readFileSync(filename);
      if (!png.subarray(0, 8).equals(Buffer.from([137, 80, 78, 71, 13, 10, 26, 10])))
        throw new Error("screenshot is not PNG");
      const screenshot = path.relative(directory, filename);
      if (screenshot.startsWith("..")) throw new Error("screenshot outside session artifacts");
      let viewportScreenshot: string | undefined;
      if (driver.viewportScreenshot) {
        viewportScreenshot = `frames/${String(step).padStart(4, "0")}-viewport.png`;
        const viewport = Buffer.from(await driver.viewportScreenshot(), "base64");
        if (!viewport.subarray(0, 8).equals(png.subarray(0, 8)))
          throw new Error("viewport screenshot is not PNG");
        fs.writeFileSync(path.join(directory, viewportScreenshot), viewport, { flag: "wx" });
      }
      append(path.join(directory, "frames.jsonl"), { step, kind, name, status,
        callId: context?.id ?? null, url: await driver.url(), screenshot,
        beforeScreenshot: this.#previous, viewportScreenshot, settled, granularity: "mcp-call" });
      this.#previous = screenshot;
    } catch (error) {
      throw new Error(`INVALID_ARTIFACT: screenshot ${step}: ${String(error)}`);
    }
  }

  #appendCall(record: Record<string, unknown>) {
    append(path.join(this.#root, "mcp-calls.jsonl"), record);
  }
}

function append(filename: string, record: Record<string, unknown>) {
  const fd = fs.openSync(filename, "a");
  try {
    fs.writeSync(fd, JSON.stringify({ ...record, timestamp: new Date().toISOString() }) + "\n");
    fs.fsyncSync(fd);
  } finally {
    fs.closeSync(fd);
  }
}
