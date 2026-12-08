import fs from "node:fs";
import { isDeepStrictEqual } from "node:util";
import { createRequire } from "node:module";
import z from "../../../packages/typescript/node_modules/zod/index.js";
import type { ChromiumWebDriver } from "selenium-webdriver/chromium.js";
import { NativeClient } from "../../../packages/typescript/core/src/clients/NativeClient.ts";
import { SeleniumDriver } from "../../../packages/typescript/selenium/src/drivers/SeleniumDriver.ts";
import { PlaywrightDriver } from "../../../packages/typescript/playwright/src/drivers/PlaywrightDriver.ts";
import {
  WAITER_SNAPSHOT_SCRIPT,
  waitForPageStability,
  type WaiterSnapshot,
} from "../../../packages/typescript/core/src/drivers/PageWaiter.ts";
import { Env } from "../../../packages/typescript/core/src/Env.ts";
import { McpState } from "../../../packages/typescript/mcp/src/mcp/McpState.ts";
import { McpArtifactsStore } from "../../../packages/typescript/mcp/src/mcp/McpArtifactsStore.ts";
import type { McpTool } from "../../../packages/typescript/mcp/src/mcp/tools/McpTool.ts";
import { startMcpTool } from "../../../packages/typescript/mcp/src/mcp/tools/startMcpTool.ts";
import { stopMcpTool } from "../../../packages/typescript/mcp/src/mcp/tools/stopMcpTool.ts";
import { doMcpTool } from "../../../packages/typescript/mcp/src/mcp/tools/doMcpTool.ts";
import { getMcpTool } from "../../../packages/typescript/mcp/src/mcp/tools/getMcpTool.ts";
import { checkMcpTool } from "../../../packages/typescript/mcp/src/mcp/tools/checkMcpTool.ts";
import { waitMcpTool } from "../../../packages/typescript/mcp/src/mcp/tools/waitMcpTool.ts";
import { fetchAccessibilityTreeMcpTool } from "../../../packages/typescript/mcp/src/mcp/tools/fetchAccessibilityTreeMcpTool.ts";
import { directMcpTools } from "../../../packages/typescript/mcp/src/mcp/tools/directMcpTools.ts";
import { BaseTool } from "../../../packages/typescript/core/src/tools/BaseTool.ts";
import { SessionRecorder } from "./SessionRecorder.ts";
import { readCurrentSnapshot } from "./captureCurrentScreenshot.ts";
import { installProviderFetch } from "./providerFetch.ts";
import { installBoundedShadowQueries, ShadowQueryConnection } from "./boundedShadowQueries.ts";
import {
  closeCloakBrowserSessions,
  installBrowserStart,
} from "./startCloakBrowser.ts";

const { WebDriver, error: seleniumError }: typeof import("selenium-webdriver") = createRequire(
  import.meta.url,
)("../../../packages/typescript/node_modules/selenium-webdriver");

const policyPath = process.env.ALUMNIUM_MCP_SESSION_POLICY;
const artifactRoot = process.env.ALUMNIUM_MCP_ARTIFACTS_DIR;
if (!policyPath || !artifactRoot)
  throw new Error(
    "CONFIGURATION_DRIFT: missing benchmark policy/artifact path",
  );
const policy = JSON.parse(fs.readFileSync(policyPath, "utf8"));
const browser = policy.browser ?? "selenium";
if (!["selenium", "playwright", "cloakbrowser-legacy"].includes(browser))
  throw new Error("CONFIGURATION_DRIFT: unsupported benchmark browser");
const playwright = browser !== "selenium";
const mode = Env.ALUMNIUM_MCP_MODE;
if (
  !["agentic", "direct"].includes(mode) ||
  Env.ALUMNIUM_DRIVER !== (playwright ? "playwright" : "selenium") ||
  Env.ALUMNIUM_CACHE !== false
)
  throw new Error(
    "CONFIGURATION_DRIFT: expected approved agentic/direct driver with caches disabled",
  );
// Direct mode exposes the agentic actor's native tools, plus a seconds-based wait and
// JavaScript. Remove the rest before the server registers them.
const DIRECT_TOOLS = new Set([
  "click", "drag_and_drop", "drag_slider", "execute_javascript", "hover", "navigate_back", "navigate_to_url",
  "press_key", "print_to_pdf", "scroll", "switch_to_next_tab", "switch_to_previous_tab",
  "type", "upload", "wait",
]);
for (let index = directMcpTools.length - 1; index >= 0; index--)
  if (!DIRECT_TOOLS.has(directMcpTools[index]!.name)) directMcpTools.splice(index, 1);
if (directMcpTools.length !== DIRECT_TOOLS.size)
  throw new Error("CONFIGURATION_DRIFT: direct MCP tool set differs from the approved actor tools");
// Direct wait is a primitive actor call counted by BaseTool; agentic wait is counted by the recorder.
const recorder = new SessionRecorder(artifactRoot, policy, { countWait: mode === "agentic" });
installProviderFetch(artifactRoot);
if (playwright) installBrowserStart(browser);
let startingDriver: SeleniumDriver | undefined;
const sessionsReady: Record<string, Promise<void>> = {};
const observers: Record<string, () => Promise<boolean>> = {};
const shadowConnections: Record<string, () => void> = {};

// Bound native navigation, including the initial visit before registration.
// A page-load timeout leaves the actual page available for evidence and retry.
const get = WebDriver.prototype.get;
WebDriver.prototype.get = async function (url) {
  await this.manage().setTimeouts({ pageLoad: 60_000, script: 10_000 });
  try {
    await get.call(this, url);
  } catch (error) {
    if (!(error instanceof seleniumError.TimeoutError)) throw error;
    captureEvent("navigation-timeout", { url, error: String(error) });
  }
};

// A failed initial navigation occurs before upstream registers the session.
const visit = SeleniumDriver.prototype.visit;
SeleniumDriver.prototype.visit = async function (url) {
  if (!registered) startingDriver = this;
  try {
    await visit.call(this, url);
  } catch (error) {
    if (!registered) {
      await this.quit().catch(() => {});
      startingDriver = undefined;
    }
    throw error;
  }
};
let registered = false;

const register = McpState.registerDriver.bind(McpState);
McpState.registerDriver = function (id, al, rawDriver, store) {
  register(id, al, rawDriver, store);
  registered = true;
  startingDriver = undefined;
  if (
    !(
      (playwright && al.driver instanceof PlaywrightDriver) ||
      (!playwright && al.driver instanceof SeleniumDriver)
    ) ||
    !(al.client instanceof NativeClient)
  )
    throw new Error(
      "CONFIGURATION_DRIFT: expected approved native browser session",
    );
  const driver = al.driver;
  if (driver instanceof SeleniumDriver && rawDriver instanceof WebDriver) {
    shadowConnections[id] = installBoundedShadowQueries(
      z.custom<ChromiumWebDriver>().parse(rawDriver),
      async () => {
        const options = z.object({ debuggerAddress: z.string() }).parse(
          (await rawDriver.getCapabilities()).get("goog:chromeOptions"),
        );
        return ShadowQueryConnection.connect(options.debuggerAddress, await rawDriver.getWindowHandle());
      },
      (stage, details) => captureEvent(stage, { id, ...details }),
    );
  }
  const settle = () => settleDriver(driver, rawDriver);
  observers[id] = settle;
  let viewportScreenshot: (() => Promise<string>) | undefined;
  if (driver.fullPageScreenshot) {
    if (driver instanceof SeleniumDriver && rawDriver instanceof WebDriver)
      viewportScreenshot = () => rawDriver.takeScreenshot();
    else if (driver instanceof PlaywrightDriver)
      viewportScreenshot = async () =>
        (await driver.page.screenshot({ fullPage: false })).toString("base64");
    else
      throw new Error(
        "CONFIGURATION_DRIFT: native browser required for viewport capture",
      );
  }
  recorder.attach(id, store.dir, {
    url: async () => al.driver.url(),
    screenshot: () => al.driver.screenshot(),
    ...(viewportScreenshot ? { viewportScreenshot } : {}),
    settle,
  });
  if (driver instanceof SeleniumDriver) {
    fs.writeFileSync(`${store.dir}/shadow-query-policy.json`, JSON.stringify({
      queryTimeoutMs: 2000,
      refinementBudgetMs: 10_000,
      fullAccessibilityTreePreserved: true,
      connection: "independent-cdp",
      nodeIdentity: "backendDOMNodeId",
    }, null, 2));
  }
  // The client creates its session asynchronously; every later MCP call on this
  // browser waits for this check. Agentic mode disables ExecuteJavascriptTool
  // through alumnium:options.disabledTools, so the actor never receives it.
  const ready = al.client.session.then((session) => {
    const tools = {
      disabled: [...al.disabledTools],
      session: session.tools.map((tool) => tool.function.name),
    };
    if (
      mode === "agentic" &&
      (!tools.disabled.includes("ExecuteJavascriptTool") || tools.session.includes("ExecuteJavascriptTool"))
    )
      throw new Error(
        "CONFIGURATION_DRIFT: agentic actor advertises arbitrary JavaScript",
      );
    const effective = {
      model: `${session.model.provider}/${session.model.name}`,
      driver: driver.constructor.name,
      mode,
      planner: session.planner,
      excludeAttributes: [...session.excludeAttributes],
      fullPageScreenshot: driver.fullPageScreenshot,
    };
    fs.writeFileSync(
      `${store.dir}/native-tools.json`,
      JSON.stringify(tools, null, 2),
    );
    fs.writeFileSync(
      `${store.dir}/effective-session.json`,
      JSON.stringify(effective, null, 2),
    );
    if (
      !isDeepStrictEqual(effective, {
        model: "aws/us.openai.gpt-5.6-luna",
        // Alumnium drives Chrome over Selenium with CdpDriver, a SeleniumDriver subclass.
        driver: playwright ? "PlaywrightDriver" : "CdpDriver",
        mode,
        planner: false,
        excludeAttributes: ["url"],
        fullPageScreenshot: Env.ALUMNIUM_FULL_PAGE_SCREENSHOT,
      })
    )
      throw new Error(
        "CONFIGURATION_DRIFT: effective session differs from approved settings",
      );
  });
  ready.catch(() => {});
  sessionsReady[id] = ready;
};

const executeTool = BaseTool.executeToolCall;
BaseTool.executeToolCall = async function (call, tools, driver) {
  recorder.countAction();
  return executeTool.call(this, call, tools, driver);
};

// Reuse the native do/get/check screenshot, after a bounded settling wait.
const saveScreenshot = McpArtifactsStore.saveScreenshot;
McpArtifactsStore.saveScreenshot = async function (props) {
  captureEvent("native-settle-start", { id: props.id });
  const loaded = await observers[props.id]!();
  captureEvent("native-screenshot-start", { id: props.id, loaded });
  const filename = await saveScreenshot.call(this, props);
  if (!filename)
    throw new Error("INVALID_ARTIFACT: native screenshot capture failed");
  captureEvent("native-screenshot-complete", { id: props.id, filename });
  recorder.useScreenshot(props.id, filename, loaded);
  return filename;
};

const cleanup = McpState.cleanupDriver.bind(McpState);
McpState.cleanupDriver = async function (id) {
  const al = McpState.getDriverAlumni(id);
  try {
    await recorder.finish(id);
    // Persist usage before tracing can block or fail during shutdown.
    await McpState.getDriverState(id).artifactsStore.writeJson(
      "token-stats.json",
      await al.getStats(),
    );
    return await cleanup(id);
  } catch (error) {
    await al.quit().catch(() => {});
    throw error;
  } finally {
    shadowConnections[id]?.();
    delete shadowConnections[id];
  }
};
const cleanupAll = McpState.cleanupAllDrivers.bind(McpState);
let shutdown: Promise<void> | undefined;
McpState.cleanupAllDrivers = function () {
  return (shutdown ??= (async () => {
    await recorder.drain();
    try {
      await cleanupAll();
    } finally {
      for (const close of Object.values(shadowConnections)) close();
      await startingDriver?.quit();
      await closeCloakBrowserSessions();
    }
  })());
};
// Covers startup before upstream installs its driver cleanup hooks. Once both
// handlers exist, the shared promise still cleans up the session exactly once.
for (const signal of ["SIGINT", "SIGTERM"] as const) {
  process.once(signal, () => {
    void McpState.cleanupAllDrivers().finally(() => process.exit(0));
  });
}

wrap(startMcpTool);
wrap(stopMcpTool);
wrap(doMcpTool);
wrap(getMcpTool);
wrap(checkMcpTool);
wrap(waitMcpTool);
wrap(fetchAccessibilityTreeMcpTool);
for (const tool of directMcpTools) wrap(tool);

// The actual upstream CLI still supplies the MCP server and agentic tool schemas.
await import("../../../packages/typescript/cli/src/cli/bin.ts");

function wrap<Input>(tool: {
  name: string;
  execute: (input: Input) => Promise<McpTool.Output>;
}) {
  const execute = tool.execute;
  tool.execute = (input) =>
    recorder.run(tool.name, input, async () => {
      const id = z.object({ id: z.string() }).safeParse(input).data?.id;
      if (id && sessionsReady[id]) await sessionsReady[id];
      const result = await execute(input);
      // start registers the browser during execution; surface session drift now.
      for (const ready of Object.values(sessionsReady)) await ready;
      return result;
    });
}

async function settleDriver(driver: unknown, rawDriver: unknown): Promise<boolean> {
  if (
    !(driver instanceof SeleniumDriver) &&
    !(driver instanceof PlaywrightDriver)
  )
    throw new Error("CONFIGURATION_DRIFT: approved browser driver required");
  let samples = 0;
  const result = await waitForPageStability(async () => {
    const sample = ++samples;
    if (sample === 1) captureEvent("snapshot-start", { sample });
    const pending = setTimeout(
      () => captureEvent("snapshot-still-pending", { sample }),
      5000,
    );
    pending.unref();
    try {
      const state: WaiterSnapshot | null =
        driver instanceof SeleniumDriver && rawDriver instanceof WebDriver
          ? await readCurrentSnapshot(() => rawDriver.executeScript<WaiterSnapshot | null>(
              `return ${WAITER_SNAPSHOT_SCRIPT} ?? null`,
            ))
          : driver instanceof PlaywrightDriver
            ? await readCurrentSnapshot<WaiterSnapshot | null>(() =>
                driver.page.evaluate(WAITER_SNAPSHOT_SCRIPT),
              )
            : null;
      if (sample === 1)
        captureEvent("snapshot-complete", {
          sample,
          readyState: state?.readyState,
          pendingRequests: state?.pendingRequests.length,
          pendingTimeouts: state?.pendingTimeouts,
        });
      return state;
    } finally {
      clearTimeout(pending);
    }
  }, 500);
  captureEvent("settle-complete", { samples, result });
  return result.loaded;
}

function captureEvent(stage: string, details: Record<string, unknown>) {
  fs.appendFileSync(
    `${artifactRoot}/capture-events.jsonl`,
    JSON.stringify({ stage, ...details, at: new Date().toISOString() }) + "\n",
  );
}
