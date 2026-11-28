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

export async function deliver({ config, cwd, branch, session, attention, run }) {
  if (!checkPins(config, cwd, branch, session.sessionId) || config.wakeEnabled !== true) return;
  const value = await attention();
  if (!value || !Number.isSafeInteger(value.revision) || value.revision < 0 || typeof value.due !== "boolean") {
    throw new Error("Invalid suggestion attention metadata; no wake sent");
  }
  if (!value.revision && !value.due) return;
  const claim = await run("wake", { revision: value.revision });
  if (claim.send_permitted !== true) return;
  if (typeof claim.operation_key !== "string" || !/^wake-\d+-[0-9a-f]{32}$/.test(claim.operation_key)) {
    throw new Error("Invalid suggestion wake claim; no wake sent");
  }
  try {
    await session.send({ prompt: PROMPT });
  } catch (error) {
    await run("wake_receipt", { operation_key: claim.operation_key, state: "uncertain" });
    throw error;
  }
  await run("wake_receipt", { operation_key: claim.operation_key, state: "accepted" });
}
