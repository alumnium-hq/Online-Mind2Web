import path from "node:path";
import { Alumni } from "../../../packages/typescript/alumnium/src/Alumni.ts";
import { PlaywrightDriver } from "../../../packages/typescript/playwright/src/drivers/PlaywrightDriver.ts";
import { McpArtifactsStore } from "../../../packages/typescript/mcp/src/mcp/McpArtifactsStore.ts";
import { McpState } from "../../../packages/typescript/mcp/src/mcp/McpState.ts";
import { McpTool } from "../../../packages/typescript/mcp/src/mcp/tools/McpTool.ts";
import { startMcpTool } from "../../../packages/typescript/mcp/src/mcp/tools/startMcpTool.ts";
import { DragSliderTool } from "../../../packages/typescript/core/src/tools/DragSliderTool.ts";
import { NavigateBackTool } from "../../../packages/typescript/core/src/tools/NavigateBackTool.ts";
import { NavigateToUrlTool } from "../../../packages/typescript/core/src/tools/NavigateToUrlTool.ts";
import { PrintToPdfTool } from "../../../packages/typescript/core/src/tools/PrintToPdfTool.ts";
import { ScrollTool } from "../../../packages/typescript/core/src/tools/ScrollTool.ts";
import { SwitchToNextTabTool } from "../../../packages/typescript/core/src/tools/SwitchToNextTabTool.ts";
import { SwitchToPreviousTabTool } from "../../../packages/typescript/core/src/tools/SwitchToPreviousTabTool.ts";
import z from "../../../packages/typescript/node_modules/zod/index.js";
import { launchCloakBrowser, type CloakSession } from "./launchCloakBrowser.ts";
import { launchPlaywrightBrowser, type PlaywrightSession } from "./launchPlaywrightBrowser.ts";

const Capabilities = z
  .object({
    platformName: z.literal("chrome"),
    "goog:chromeOptions": z
      .object({
        args: z.tuple([
          z.literal("--window-size=1280,960"),
          z.literal("--force-device-scale-factor=1"),
        ]),
      })
      .strict(),
    "alumnium:options": z
      .object({
        baseUrl: z.string(),
        headless: z.boolean(),
        excludeAttributes: z.tuple([z.literal("url")]),
        fullPageScreenshot: z.boolean(),
        planner: z.literal(false),
        profile: z.string().optional(),
        disabledTools: z.tuple([z.literal("ExecuteJavascriptTool")]).optional(),
      })
      .strict(),
  })
  .strict();
const sessions = new Set<CloakSession | PlaywrightSession>();

/** Override only browser startup; keep the upstream MCP tools and Playwright driver. */
export function installBrowserStart(browser: "playwright" | "cloakbrowser-legacy") {
  const tool = McpTool.define("start", {
    description: startMcpTool.description,
    inputSchema: startMcpTool.inputSchema,
    async execute(input) {
      if (input.server_url)
        throw new Error(
          "CONFIGURATION_DRIFT: CloakBrowser uses a local fresh session",
        );
      const capabilities = Capabilities.parse(JSON.parse(input.capabilities));
      const options = capabilities["alumnium:options"];
      const id = McpState.generateDriverId(
        `${path.basename(process.cwd())}-${Date.now()}`,
      );
      const store = new McpArtifactsStore(id);
      if (options.profile && browser === "playwright")
        throw new Error("CONFIGURATION_DRIFT: persistent profiles are only approved for CloakBrowser");
      const session = browser === "playwright"
        ? await launchPlaywrightBrowser(options.headless)
        : await launchCloakBrowser(options.headless, undefined, options.profile);
      sessions.add(session);
      let registered = false;
      try {
        const al = new Alumni(session.page, {
          extraTools: [
            DragSliderTool,
            NavigateBackTool,
            NavigateToUrlTool,
            PrintToPdfTool,
            ScrollTool,
            SwitchToNextTabTool,
            SwitchToPreviousTabTool,
          ],
          planner: false,
          disabledTools: options.disabledTools,
          // Match Alumnium's start tool, which enables change analysis unless
          // a session opts out; Alumni alone defaults to ALUMNIUM_CHANGE_ANALYSIS.
          changeAnalysis: true,
          excludeAttributes: ["url"],
        });
        if (!(al.driver instanceof PlaywrightDriver))
          throw new Error(
            "CONFIGURATION_DRIFT: CloakBrowser must use PlaywrightDriver",
          );
        al.driver.fullPageScreenshot = options.fullPageScreenshot;
        const quit = al.driver.quit.bind(al.driver);
        al.driver.quit = async () => {
          try {
            await quit();
          } finally {
            await session.close();
            sessions.delete(session);
          }
        };
        await store.writeJson("browser-metadata.json", session.metadata);
        // Register before navigation so timeouts still leave evidence to inspect.
        registered = true;
        McpState.registerDriver(id, al, session.page, store);
        let navigationError: string | undefined;
        try {
          await al.driver.visit(options.baseUrl);
        } catch (error) {
          if (!(error instanceof Error) || error.name !== "TimeoutError")
            throw error;
          navigationError = error.message;
        }
        const model = await al.model();
        return [
          {
            type: "text",
            text: JSON.stringify({
              id,
              driver: "playwright",
              browser,
              model: `${model.provider}/${model.name}`,
              platform_name: "chrome",
              ...(navigationError ? { navigation_error: navigationError } : {}),
            }),
          },
        ];
      } catch (error) {
        if (registered) await McpState.cleanupDriver(id).catch(() => {});
        await session.close().catch(() => {});
        sessions.delete(session);
        throw error;
      }
    },
  });
  startMcpTool.execute = tool.execute;
}

export async function closeCloakBrowserSessions(): Promise<void> {
  try {
    await Promise.all([...sessions].map((session) => session.close()));
  } finally {
    sessions.clear();
  }
}
