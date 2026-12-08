import fs from "node:fs";
import path from "node:path";
import { Client } from "../../../packages/typescript/node_modules/@modelcontextprotocol/sdk/dist/esm/client/index.js";
import { StdioClientTransport } from "../../../packages/typescript/node_modules/@modelcontextprotocol/sdk/dist/esm/client/stdio.js";
import z from "../../../packages/typescript/node_modules/zod/index.js";

const directory = process.argv[2];
if (!directory) throw new Error("Missing preflight directory");
const root = path.resolve(import.meta.dir, "../../..");
const policy = JSON.parse(
  fs.readFileSync(path.join(directory, "session-policy.json"), "utf8"),
);
const environment = z
  .record(z.string(), z.string())
  .parse(
    JSON.parse(fs.readFileSync(path.join(directory, "mcp-env.json"), "utf8")),
  );
const mode = z.enum(["agentic", "direct"]).parse(environment.ALUMNIUM_MCP_MODE);
const inherited = Object.fromEntries(
  Object.entries(process.env).filter(
    (entry): entry is [string, string] =>
      entry[1] !== undefined && !entry[0].startsWith("ALUMNIUM_"),
  ),
);
const transport = new StdioClientTransport({
  command:
    process.argv[3] ??
    path.join(root, "benchmarks/online-mind2web/.venv/bin/python"),
  args: [
    path.join(root, "benchmarks/online-mind2web/omw/mcp_launch.py"),
    process.execPath,
    path.join(root, "benchmarks/online-mind2web/mcp/bootstrap.ts"),
    "mcp",
    "--mode",
    mode,
  ],
  cwd: path.join(root, "packages/typescript"),
  env: { ...inherited, ...environment },
  stderr: "pipe",
});
const client = new Client({
  name: "online-mind2web-preflight",
  version: "1.0",
});
const calls: unknown[] = [];
let id: string | undefined;
try {
  await client.connect(transport);
  const listed = await client.listTools();
  fs.writeFileSync(
    path.join(directory, "tools.json"),
    JSON.stringify(listed, null, 2),
  );
  const expectedTools = mode === "direct"
    ? ["click", "drag_and_drop", "drag_slider", "execute_javascript", "fetch_accessibility_tree", "hover", "navigate_back",
       "navigate_to_url", "press_key", "print_to_pdf", "scroll", "start", "stop", "switch_to_next_tab",
       "switch_to_previous_tab", "type", "upload", "wait"]
    : ["check", "do", "fetch_accessibility_tree", "get", "start", "stop", "wait"];
  if (JSON.stringify(listed.tools.map((tool) => tool.name).sort()) !== JSON.stringify(expectedTools))
    throw new Error("CONFIGURATION_DRIFT: MCP server lists unapproved tools");
  const started = await call("start", {
    capabilities: JSON.stringify(policy.capabilities),
  });
  id = z
    .object({
      id: z.string(),
      model: z.literal("aws/us.openai.gpt-5.6-luna"),
      driver: z.literal(
        policy.browser && policy.browser !== "selenium"
          ? "playwright"
          : "selenium",
      ),
    })
    .parse(JSON.parse(started)).id;
  const tools = z
    .object({ disabled: z.array(z.string()), session: z.array(z.string()) })
    .parse(
      JSON.parse(
        fs.readFileSync(
          path.join(
            z.string().parse(environment.ALUMNIUM_MCP_ARTIFACTS_DIR),
            id,
            "native-tools.json",
          ),
          "utf8",
        ),
      ),
    );
  if (
    !tools.session.includes("ClickTool") ||
    !tools.session.includes("PressKeyTool") ||
    (mode === "agentic" &&
      (!tools.disabled.includes("ExecuteJavascriptTool") || tools.session.includes("ExecuteJavascriptTool")))
  )
    throw new Error(
      "CONFIGURATION_DRIFT: native interaction tool restriction is not effective",
    );
  const tree = await call("fetch_accessibility_tree", { id });
  fs.writeFileSync(path.join(directory, "tree.xml"), tree);
  if (/\burl\s*=/.test(tree))
    throw new Error("CONFIGURATION_DRIFT: URL attribute leaked into tree");
  if (mode === "direct") {
    // Direct tools take element IDs from the latest tree and return the next one.
    const button = elementId(tree, /<button id=(\d+)[^>]*>Change color</);
    const clicked = await call("click", { id, element_id: button });
    const field = elementId(clicked, /<textbox name="Result" id=(\d+)/);
    await call("type", { id, element_id: field, text: "benchmark passed" });
  } else {
    // A no-action response is an ordinary model miss, not a broken browser route.
    // Retry the same native operation at most twice on this controlled page.
    for (const [goal, expected] of [
      ["Click the button labelled Change color.", "Color changed"],
      ["Type benchmark passed into the text field labelled Result.", "benchmark passed"],
    ]) {
      for (let retry = 0; retry < 3; retry++) {
        await call("do", { id, goal });
        if ((await call("fetch_accessibility_tree", { id })).includes(expected!)) break;
      }
    }
  }
  const finalTree = await call("fetch_accessibility_tree", { id });
  fs.writeFileSync(path.join(directory, "final-tree.xml"), finalTree);
  if (
    !finalTree.includes("benchmark passed") ||
    !finalTree.includes("Color changed")
  )
    throw new Error("Controlled multi-action task did not complete");
  if (process.argv.includes("--timeout-cleanup")) {
    // The Python supervisor interrupts this call to exercise deadline cleanup.
    await call("wait", mode === "direct" ? { id, seconds: 5 } : { id, for: 5 });
    throw new Error("Preflight supervisor did not interrupt the wait call");
  }
  await call("stop", { id, save_cache: false });
  id = undefined;
} finally {
  if (id) await call("stop", { id, save_cache: false }).catch(() => {});
  fs.writeFileSync(
    path.join(directory, "calls.json"),
    JSON.stringify(calls, null, 2),
  );
  await client.close();
}

function elementId(tree: string, pattern: RegExp): number {
  const match = tree.match(pattern);
  if (!match) throw new Error(`Controlled element ${pattern} missing from tree`);
  return Number(match[1]);
}

async function call(name: string, args: Record<string, unknown>) {
  const result = await client.callTool({ name, arguments: args }, undefined, {
    timeout: 300_000,
  });
  calls.push({ name, args, result });
  if (result.isError) throw new Error(JSON.stringify(result));
  const parsed = z
    .object({
      content: z.array(
        z.object({ type: z.string(), text: z.string().optional() }),
      ),
    })
    .parse(result);
  return parsed.content.map((item) => item.text ?? "").join("\n");
}
