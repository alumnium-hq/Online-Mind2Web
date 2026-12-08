import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import type { BinaryInfo, LaunchPersistentContextOptions } from "cloakbrowser";
import type { BrowserContext, Page } from "playwright-core";
import { windowMetadata, windowSettings } from "./launchPlaywrightBrowser.ts";

export interface CloakSession {
  page: Page;
  metadata: {
    launcher: "cloakbrowser";
    wrapperVersion: string;
    playwrightVersion: string;
    build: "legacy";
    binaryVersion: string;
    chromiumVersion: string;
    binaryPath: string;
    binarySha256: string;
    tier: string;
    headless: boolean;
    viewport: { width: number; height: number } | null;
    window: { width: number; height: number } | null;
    windowMode?: "maximized";
    windowSize?: { width: number; height: number };
    humanize: false;
    freshProfile: boolean;
    profile?: string;
    autoUpdate: false;
    tracing: { screenshots: false; snapshots: false; sources: false };
  };
  close(): Promise<void>;
}

interface CloakRuntime {
  ensureBinary(): Promise<string>;
  binaryInfo(): BinaryInfo;
  launchPersistentContext(
    options: LaunchPersistentContextOptions,
  ): Promise<CloakContext>;
}

interface CloakContext extends Pick<
  BrowserContext,
  "browser" | "pages" | "newPage" | "close"
> {
  tracing: Pick<BrowserContext["tracing"], "start">;
}

/** Launch the free legacy CloakBrowser build; Alumnium can wrap the resulting ordinary Playwright page. */
export async function launchCloakBrowser(
  headless: boolean,
  runtime?: CloakRuntime,
  profileName?: string,
): Promise<CloakSession> {
  if (process.env.CLOAKBROWSER_AUTO_UPDATE !== "false")
    throw new Error(
      "CONFIGURATION_DRIFT: CloakBrowser updates must be disabled",
    );
  if (
    process.env.CLOAKBROWSER_BINARY_PATH ||
    process.env.CLOAKBROWSER_DOWNLOAD_URL ||
    process.env.CLOAKBROWSER_SKIP_CHECKSUM ||
    process.env.CLOAKBROWSER_VERSION ||
    process.env.CLOAKBROWSER_RELEASE_CHANNEL
  )
    throw new Error(
      "CONFIGURATION_DRIFT: custom CloakBrowser binaries/channels are not supported for scored runs",
    );
  if (process.env.CLOAKBROWSER_LICENSE_KEY)
    throw new Error(
      "CONFIGURATION_DRIFT: the benchmark uses the free legacy CloakBrowser build, but a license key is set",
    );
  const cloak = runtime ?? (await import("cloakbrowser"));
  const wrapperVersion = JSON.parse(
    fs.readFileSync(
      path.join(import.meta.dir, "../node_modules/cloakbrowser/package.json"),
      "utf8",
    ),
  ).version;
  const playwrightVersion = JSON.parse(
    fs.readFileSync(
      path.join(
        import.meta.dir,
        "../node_modules/playwright-core/package.json",
      ),
      "utf8",
    ),
  ).version;
  if (wrapperVersion !== "0.5.12" || playwrightVersion !== "1.62.1")
    throw new Error(
      "CONFIGURATION_DRIFT: CloakBrowser/Playwright dependencies differ from the benchmark lock",
    );
  // The wrapper prints download banners to stdout. MCP owns that stream.
  const binaryPath = await stderrConsole(() => cloak.ensureBinary());
  const info = cloak.binaryInfo();
  if (
    info.binaryPath !== binaryPath ||
    !info.installed ||
    info.tier !== "free"
  )
    throw new Error(
      "CONFIGURATION_DRIFT: CloakBrowser binary is not the free legacy build",
    );
  const binarySha256 = await fileSha256(binaryPath);
  // A named profile persists cookies and storage across sessions, in the same
  // directory Alumnium MCP uses for alumnium:options.profile.
  const profile = profileName
    ? persistentProfileDir(profileName)
    : fs.mkdtempSync(path.join(os.tmpdir(), "omw-cloak-"));
  let context: CloakContext | undefined;
  let closing: Promise<void> | undefined;
  function close(): Promise<void> {
    return (closing ??= (async () => {
      try {
        if (context) {
          const browser = context.browser();
          try {
            await context.close();
          } finally {
            await browser?.close();
          }
        }
      } finally {
        if (!profileName) fs.rmSync(profile, { recursive: true, force: true });
      }
    })());
  }
  try {
    const settings = windowSettings(headless);
    const viewport = settings.viewport;
    context = await stderrConsole(() =>
      cloak.launchPersistentContext({
        userDataDir: profile,
        headless,
        viewport,
        humanize: false,
        stealthArgs: true,
        args: settings.args,
        // MCP drains actions and saves evidence before it owns browser shutdown.
        // Playwright's signal handlers would otherwise close Chromium first.
        launchOptions: {
          timeout: 60_000,
          handleSIGINT: false,
          handleSIGTERM: false,
          handleSIGHUP: false,
        },
      }),
    );
    // WebJudge uses the recorder's native images and factual action ledger.
    // A separate screencast can grow to gigabytes on animated virtual tours
    // and prevent graceful cleanup. Keep only trace events: upstream cleanup
    // expects a started trace, while WebJudge gets images from the recorder.
    const tracing: CloakSession["metadata"]["tracing"] = {
      screenshots: false,
      snapshots: false,
      sources: false,
    };
    await context.tracing.start(tracing);
    const page = context.pages()[0] ?? (await context.newPage());
    page.setDefaultNavigationTimeout(60_000);
    const metadata: CloakSession["metadata"] = {
      launcher: "cloakbrowser",
      wrapperVersion,
      playwrightVersion,
      build: "legacy",
      binaryVersion: info.version,
      chromiumVersion: context.browser()?.version() ?? info.version,
      binaryPath,
      binarySha256,
      tier: info.tier,
      headless,
      viewport,
      ...(await windowMetadata(page, settings.maximized)),
      humanize: false,
      freshProfile: !profileName,
      ...(profileName ? { profile: profileName } : {}),
      autoUpdate: false,
      tracing,
    };
    return { page, metadata, close };
  } catch (error) {
    await close().catch(() => {});
    throw error;
  }
}

/** ~/.alumnium/profiles/<name>, or ALUMNIUM_MCP_PROFILES_DIR/<name>, like Alumnium MCP. */
export function persistentProfileDir(name: string): string {
  if (!/^[a-z0-9][a-z0-9_-]*$/.test(name))
    throw new Error(`CONFIGURATION_DRIFT: invalid profile name ${JSON.stringify(name)}`);
  const root =
    process.env.ALUMNIUM_MCP_PROFILES_DIR ?? path.join(os.homedir(), ".alumnium", "profiles");
  const dir = path.join(root, name);
  fs.mkdirSync(dir, { recursive: true });
  return dir;
}

async function stderrConsole<T>(operation: () => Promise<T>): Promise<T> {
  const { log, debug, info } = console;
  console.log = (...args) => console.error(...args);
  console.debug = (...args) => console.error(...args);
  console.info = (...args) => console.error(...args);
  try {
    return await operation();
  } finally {
    console.log = log;
    console.debug = debug;
    console.info = info;
  }
}

async function fileSha256(filename: string): Promise<string> {
  const hash = createHash("sha256");
  for await (const chunk of fs.createReadStream(filename)) hash.update(chunk);
  return hash.digest("hex");
}
