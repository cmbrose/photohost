import { underAdmission } from "../../../deploy/bridge-admission.mjs";

export const PROMPT = "PhotoHost suggestion work is ready. Read AGENTS.md, " +
  "api/suggestion-router.md and the suggestion protocol in " +
  ".github/skills/automated-improvement-agent/SKILL.md. " +
  "Reconcile the durable inbox using the constrained metadata tool. " +
  "Do not deploy, edit code or touch library data. A wake is not an assignment or proof of execution.";

export function checkPins(config, cwd, branch, sessionId) {
  if (config?.enabled !== true) return false;
  if (config.sessionId !== sessionId || config.workspacePath !== cwd ||
      !config.branch || config.branch === "main" || config.branch !== branch) {
    throw new Error("Suggestion router pin mismatch; disabled for this session/checkout/branch");
  }
  return true;
}

export async function deliver({ config, cwd, branch, session, attention, run, admit = underAdmission }) {
  if (!checkPins(config, cwd, branch, session.sessionId) || config.wakeEnabled !== true) return;
  const result = await admit("suggestion-poll", guard => deliverSuggestion(session, attention, run, guard));
  if (result && "attentionError" in result) throw result.attentionError;
}

export async function deliverSuggestion(session, attention, run, { check, mark }) {
  check();
  let value;
  try {
    value = await attention();
    if (!value || !Number.isSafeInteger(value.revision) || value.revision < 0 || typeof value.due !== "boolean") {
      throw new Error("Invalid suggestion attention metadata; no wake sent");
    }
  } catch (error) {
    // Nothing was launched or claimed. Release this pure HTTP read, then surface its error.
    return { attentionError: error };
  }
  if (!value.revision && !value.due) return;
  await mark(`revision-${value.revision}`);
  const claim = await run("wake", { revision: value.revision });
  if (claim.send_permitted !== true) return;
  if (typeof claim.operation_key !== "string" || !/^wake-\d+-[0-9a-f]{32}$/.test(claim.operation_key)) {
    throw new Error("Invalid suggestion wake claim; no wake sent");
  }
  await mark(claim.operation_key);
  try {
    await session.send({ prompt: PROMPT });
  } catch (error) {
    check();
    await run("wake_receipt", { operation_key: claim.operation_key, state: "uncertain" });
    throw error;
  }
  check();
  await run("wake_receipt", { operation_key: claim.operation_key, state: "accepted" });
}
export async function runMetadata(command, input, run, admit = underAdmission) {
  const key = input?.operation_key ?? input?.request_key;
  if (key !== undefined && (typeof key !== "string" || !/^[A-Za-z0-9_-]{1,100}$/.test(key))) {
    throw new Error("Invalid suggestion operation or request key.");
  }
  return admit("suggestion-metadata", async guard => {
    await guard.mark(key ?? command);
    guard.check();
    return run(command, input);
  });
}
