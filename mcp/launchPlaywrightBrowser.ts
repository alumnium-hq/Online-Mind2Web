import fs from "node:fs";
import { chromium, type Page } from "playwright-core";

export interface PlaywrightSession {
  page: Page;
  metadata: {
    launcher: "playwright";
    playwrightVersion: string;
    chromiumVersion: string;
    headless: boolean;
    freshProfile: true;
    window: { width: number; height: number } | null;
    windowMode?: "maximized";
    windowSize?: { width: number; height: number };
    tracing: { screenshots: false; snapshots: false; sources: false };
  };
  close(): Promise<void>;
}

/**
 * Browser window settings. OMW_WINDOW=maximized is a recorded per-task exception
 * (e.g. sliders whose values need a wider track) and requires a headful browser.
 */
export function windowSettings(headless: boolean) {
  const maximized = process.env.OMW_WINDOW === "maximized";
  if (process.env.OMW_WINDOW && !maximized)
    throw new Error(`CONFIGURATION_DRIFT: unknown window mode ${process.env.OMW_WINDOW}`);
  if (maximized && headless)
    throw new Error("CONFIGURATION_DRIFT: maximized windows need a headful browser");
  return {
    maximized,
    args: [maximized ? "--start-maximized" : "--window-size=1280,960", "--force-device-scale-factor=1"],
    viewport: headless ? { width: 1280, height: 960 } : null,
  };
}

/** Launch metadata describing the window: fixed size, or maximized with its actual size. */
export async function windowMetadata(page: Page, maximized: boolean) {
  if (!maximized) return { window: { width: 1280, height: 960 } };
  const windowSize = await page.evaluate<{ width: number; height: number }>("({ width: outerWidth, height: outerHeight })");
  return { window: null, windowMode: "maximized" as const, windowSize };
}

/** Plain Chromium fallback, with a fresh context and supervisor-owned cleanup. */
export async function launchPlaywrightBrowser(headless: boolean): Promise<PlaywrightSession> {
  const playwrightVersion = JSON.parse(fs.readFileSync(
    new URL("../node_modules/playwright-core/package.json", import.meta.url), "utf8",
  )).version;
  if (playwrightVersion !== "1.62.1")
    throw new Error("CONFIGURATION_DRIFT: Playwright differs from the benchmark lock");
  const settings = windowSettings(headless);
  const browser = await chromium.launch({
    headless,
    args: settings.args,
    handleSIGINT: false,
    handleSIGTERM: false,
    handleSIGHUP: false,
  });
  try {
    const context = await browser.newContext({
      viewport: settings.viewport,
      ...(headless ? { deviceScaleFactor: 1 } : {}),
    });
    const tracing = { screenshots: false, snapshots: false, sources: false } as const;
    await context.tracing.start(tracing);
    const page = await context.newPage();
    page.setDefaultNavigationTimeout(60_000);
    return {
      page,
      metadata: {
        launcher: "playwright", playwrightVersion, chromiumVersion: browser.version(),
        headless, freshProfile: true, ...(await windowMetadata(page, settings.maximized)), tracing,
      },
      close: () => browser.close(),
    };
  } catch (error) {
    await browser.close();
    throw error;
  }
}
