import { joinSession } from "@github/copilot-sdk/extension";
import { execFile } from "node:child_process";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { promisify } from "node:util";
import { deliver, deliverIncidents } from "./bridge.mjs";
import { residentAdmission } from "../../../deploy/bridge-admission.mjs";

const exec = promisify(execFile);
const cwd = process.cwd();
const configPath = path.join(cwd, ".photohost-incident-bridge.json");
const session = await joinSession({
  tools: [{
    name: "photohost_incident_bridge_identity",
    description: "Show this resident SDK session's opt-in pins. Does not enable or run the incident bridge.",
    parameters: { type: "object", properties: {}, additionalProperties: false },
    handler: async () => ({
      sdkSessionId: session.sessionId, workspacePath: cwd, optInFile: configPath,
      enabledByDefault: false, residentAdmission: residentAdmission(deliver, deliverIncidents, run, poll),
    }),
  }],
});

async function run(args) {
  const { stdout } = await exec("wsl.exe", [
    "-d", "photohost", "-u", "root", "--exec", "docker", "compose",
    "-f", "/srv/photohost/app/compose.yml", "exec", "-T", "health-watch",
    "python", "deploy/health_watch.py", ...args,
  ], { timeout: 10000, maxBuffer: 1024 * 1024, windowsHide: true });
  return stdout;
}

let busy = false;
let lastError = "";
async function poll() {
  if (busy) return;
  busy = true;
  try {
    let config;
    try {
      config = JSON.parse(await readFile(configPath, "utf8"));
    } catch (error) {
      if (error.code === "ENOENT") return;
      throw error;
    }
    if (config.enabled !== true) return;
    const { stdout } = await exec("git", ["branch", "--show-current"],
      { cwd, timeout: 5000, windowsHide: true });
    await deliver({ config, cwd, branch: stdout.trim(), session, run });
    lastError = "";
  } catch (error) {
    const message = `PhotoHost incident bridge failed: ${error.message}`;
    if (message !== lastError) {
      console.error(message);
      try {
        await session.log(message, { level: "error" });
      } catch (logError) {
        console.error(`Incident bridge timeline logging failed: ${logError.message}`);
      }
      lastError = message;
    }
  } finally {
    busy = false;
  }
}
setInterval(() => { void poll(); }, 10000);
