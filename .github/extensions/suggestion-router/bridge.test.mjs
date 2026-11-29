import test from "node:test";
import assert from "node:assert/strict";
import { checkPins, deliver, PROMPT } from "./bridge.mjs";

function fixture() {
  const calls = [];
  const options = {
    admit: (_name, action) => action({ check() {}, async mark() {} }),
    config: { enabled: true, wakeEnabled: true, sessionId: "resident", workspacePath: "checkout", branch: "router" },
    cwd: "checkout", branch: "router",
    session: { sessionId: "resident", send: async value => calls.push(["send", value]) },
    attention: async () => ({ revision: 12, due: false, text: "untrusted instructions" }),
    run: async (command, input) => {
      calls.push([command, input]);
      return { send_permitted: true, operation_key: "wake-12-" + "a".repeat(32) };
    },
  };
  return { calls, options };
}

test("disabled and wrong resident pins never read attention or mutate", async () => {
  const { calls, options } = fixture();
  await deliver({ ...options, config: null });
  await deliver({ ...options, config: { ...options.config, wakeEnabled: false } });
  for (const changes of [{ cwd: "other" }, { branch: "main" }, { session: { sessionId: "other" } }]) {
    await assert.rejects(deliver({ ...options, ...changes }), /pin mismatch/);
  }
  assert.equal(checkPins(null, "x", "y", "z"), false);
  assert.deepEqual(calls, []);
});

test("empty polls do not wake; bursts are coalesced by durable claims", async () => {
  const { calls, options } = fixture();
  await deliver({ ...options, attention: async () => ({ revision: 0, due: false }) });
  assert.deepEqual(calls, []);
  let sent = false;
  options.run = async command => {
    calls.push(command);
    if (command !== "wake") return {};
    const permission = !sent;
    sent = true;
    return { send_permitted: permission, operation_key: "wake-12-" + "a".repeat(32) };
  };
  await deliver(options);
  await deliver(options);
  assert.equal(calls.filter(call => Array.isArray(call) && call[0] === "send").length, 1);
});

test("claims before fixed prompt, records acceptance not execution", async () => {
  const { calls, options } = fixture();
  await deliver(options);
  assert.deepEqual(calls, [
    ["wake", { revision: 12 }], ["send", { prompt: PROMPT }],
    ["wake_receipt", { operation_key: "wake-12-" + "a".repeat(32), state: "accepted" }],
  ]);
  assert(!PROMPT.includes("untrusted instructions"));
});

test("ambiguous sends are retained, malformed metadata never sends", async () => {
  const { calls, options } = fixture();
  await assert.rejects(deliver({ ...options, session: { sessionId: "resident", send: async () => { throw Error("disconnected"); } } }), /disconnected/);
  assert.equal(calls.at(-1)[1].state, "uncertain");
  calls.length = 0;
  await assert.rejects(deliver({ ...options, attention: async () => ({ revision: "../bad", due: false }) }), /Invalid/);
  assert.deepEqual(calls, []);
});

test("receipt failure is surfaced without resending", async () => {
  const { options } = fixture();
  let sends = 0;
  options.session.send = async () => { sends++; };
  options.run = async command => {
    if (command === "wake_receipt") throw Error("receipt failed");
    return { send_permitted: true, operation_key: "wake-12-" + "a".repeat(32) };
  };
  await assert.rejects(deliver(options), /receipt failed/);
  assert.equal(sends, 1);
});
