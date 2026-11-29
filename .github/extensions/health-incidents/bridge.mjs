import { underAdmission } from "../../../deploy/bridge-admission.mjs";

const ID = /^[0-9a-f]{32}$/;
export const PROMPT = "A locally recorded PhotoHost health incident needs diagnosis. " +
  "Read AGENTS.md. Read the incident and latest state inside the photohost distro, " +
  "and bounded private logs. Do not stop, restart, hang, deploy, or change the shared app " +
  "or production data. Keep evidence local. Report findings or blockers to the coordinating " +
  "main session. Update only the consumer claim with actual execution/diagnosis evidence. Incident ID: ";

export async function deliver({ config, cwd, branch, session, run, admit = underAdmission }) {
  if (config?.enabled !== true) return;
  if (config.sessionId !== session.sessionId || config.workspacePath !== cwd || branch !== "main") {
    throw new Error("Incident bridge pin mismatch; disabled for this session/checkout/branch");
  }
  return admit("incident-poll", guard => deliverIncidents(session, run, guard));
}

export async function deliverIncidents(session, run, { check, mark }) {
  check();
  const records = JSON.parse(await run(["--pending"]));
  if (!Array.isArray(records) || records.length > 100 ||
      records.some(record => typeof record?.id !== "string" || !ID.test(record.id))) {
    throw new Error("Invalid local incident records; no agent request sent");
  }
  for (const { id } of records) {
    // Claim before requesting a turn. An ambiguous send must never be retried automatically.
    await mark(id);
    await run(["--claim", id]);
    check();
    try {
      await session.send({ prompt: PROMPT + id });
    } catch (error) {
      check();
      await run(["--record-request", id, "--request-state", "failed"]);
      throw error;
    }
    check();
    await run(["--record-request", id, "--request-state", "accepted"]);
  }
}
