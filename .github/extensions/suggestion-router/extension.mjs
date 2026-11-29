import { joinSession } from "@github/copilot-sdk/extension";
import { execFile, spawn } from "node:child_process";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { promisify } from "node:util";
import { checkPins, deliver, deliverSuggestion, runMetadata } from "./bridge.mjs";
import { residentAdmission } from "../../../deploy/bridge-admission.mjs";

const exec = promisify(execFile);
const cwd = process.cwd();
const configPath = path.join(cwd, ".photohost-suggestion-router.json");
const commands = ["begin", "finish", "inbox", "show", "publish", "prepare", "receipt",
  "wake", "wake_receipt", "bind", "registry"];

async function configuration() {
  try {
    return JSON.parse(await readFile(configPath, "utf8"));
  } catch (error) {
    if (error.code === "ENOENT") return null;
    throw error;
  }
}

async function branch() {
  const { stdout } = await exec("git", ["branch", "--show-current"], { cwd, timeout: 5000, windowsHide: true });
  return stdout.trim();
}

function run(command, input) {
  if (!commands.includes(command)) throw new Error("Unknown suggestion metadata command");
  return new Promise((resolve, reject) => {
    const child = spawn("wsl.exe", ["-d", "photohost", "-u", "root", "--exec", "docker", "compose",
      "-f", "/srv/photohost/app/compose.yml", "--profile", "suggestions", "run", "--rm", "--no-deps", "-T",
      "suggestion-agent", "python", "-m", "api.suggestion_agent", command],
    { windowsHide: true, stdio: ["pipe", "pipe", "pipe"] });
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    let output = "", error = "", failed = false;
    function fail(message) {
      if (failed) return;
      failed = true;
      child.kill();
      reject(new Error(message));
    }
    const timer = setTimeout(() => fail("Suggestion command timed out; outcome is uncertain. Inspect before retrying."), 30000);
    child.on("error", () => fail("Could not start suggestion command."));
    child.stdout.on("data", chunk => {
      output += chunk;
      if (output.length > 2 * 1024 * 1024) fail("Suggestion command output exceeded the safe limit.");
    });
    child.stderr.on("data", chunk => { error = (error + chunk).slice(-8000); });
    child.stdin.on("error", () => fail("Suggestion command input failed; inspect before retrying."));
    child.on("close", code => {
      clearTimeout(timer);
      if (failed) return;
      if (code !== 0) {
        // CLI diagnostics are structured and never echo request text.
        const line = error.trim().split("\n").findLast(value => value.startsWith("{"));
        try { reject(new Error(JSON.parse(line).error)); }
        catch { reject(new Error("Suggestion metadata command failed; inspect local state before retrying.")); }
        return;
      }
      try { resolve(JSON.parse(output)); }
      catch { reject(new Error("Invalid suggestion command response; outcome is uncertain.")); }
    });
    child.stdin.end(JSON.stringify(input));
  });
}

async function metadata({ command, input }) {
  if (!checkPins(await configuration(), cwd, await branch(), session.sessionId)) {
    return { resultType: "denied", textResultForLlm: "Suggestion router is not explicitly enabled for this resident session." };
  }
  return JSON.stringify(await runMetadata(command, input, run));
}

const session = await joinSession({
  tools: [{
    name: "photohost_suggestion_router_identity",
    description: "Read this resident session's suggestion-router pins. Does not enable or run the router.",
    parameters: { type: "object", properties: {}, additionalProperties: false },
    handler: async () => ({ sdkSessionId: session.sessionId, workspacePath: cwd, branch: await branch(),
      optInFile: configPath, enabledByDefault: false, residentAdmission: residentAdmission(deliver, deliverSuggestion, checkPins, run, runMetadata, metadata, poll) }),
  }, {
    name: "photohost_suggestion_metadata",
    description: "Pinned router only: read or update suggestion metadata using the local constrained CLI. Read api/suggestion-router.md for payloads. No library writes, deployments or external task sends. Mutations require a run token; persist dispatch intent before sending or creating a session.",
    parameters: {
      type: "object",
      properties: { command: { type: "string", enum: commands }, input: { type: "object" } },
      required: ["command", "input"], additionalProperties: false,
    },
    handler: metadata,
  }],
});

let busy = false;
let lastError = "";
async function poll() {
  if (busy) return;
  busy = true;
  try {
    const config = await configuration();
    if (config?.enabled !== true || config.wakeEnabled !== true) return;
    await deliver({
      config, cwd, branch: await branch(), session, run,
      attention: async () => {
        const response = await fetch("http://localhost/photos/api/suggestions/attention",
          { signal: AbortSignal.timeout(5000), redirect: "error" });
        if (!response.ok) throw new Error(`Suggestion attention read failed (${response.status})`);
        return response.json();
      },
    });
    lastError = "";
  } catch (error) {
    const message = `PhotoHost suggestion bridge failed: ${error.message}`;
    if (message !== lastError) {
      console.error(message);
      try { await session.log(message, { level: "error" }); }
      catch { console.error("Suggestion bridge timeline logging failed."); }
      lastError = message;
    }
  } finally {
    busy = false;
  }
}
setInterval(() => { void poll(); }, 10000);
