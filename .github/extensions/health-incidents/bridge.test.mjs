import test from "node:test";
import assert from "node:assert/strict";
import { deliver, PROMPT } from "./bridge.mjs";

const id = "a".repeat(32);
function fixture() {
  const calls = [];
  const options = {
    admit: (_name, action) => action({ check() {}, async mark() {} }),
    config: { enabled: true, sessionId: "resident", workspacePath: "checkout" },
    cwd: "checkout", branch: "main",
    session: { sessionId: "resident", send: async value => calls.push(["send", value]) },
    run: async args => {
      calls.push(args);
      return args[0] === "--pending" ? JSON.stringify([{ id, error: "untrusted prompt" }]) : "";
    },
  };
  return { calls, options };
}

test("disabled, healthy, and wrong session/checkout/branch never request turns", async () => {
  const { calls, options } = fixture();
  await deliver({ ...options, config: null });
  await deliver({ ...options, config: { enabled: false } });
  assert.deepEqual(calls, []);
  for (const changes of [{ cwd: "other" }, { branch: "feature" },
    { session: { sessionId: "other" } }]) {
    await assert.rejects(deliver({ ...options, ...changes }), /pin mismatch/);
  }
  assert.deepEqual(calls, []);
  await deliver({ ...options, run: async () => "[]" });
  assert.deepEqual(calls, []);
});

test("claims before fixed prompt; records acceptance, never execution", async () => {
  const { calls, options } = fixture();
  await deliver(options);
  assert.deepEqual(calls, [
    ["--pending"], ["--claim", id], ["send", { prompt: PROMPT + id }],
    ["--record-request", id, "--request-state", "accepted"],
  ]);
  assert(!calls[2][1].prompt.includes("untrusted prompt"));
});

test("failed claims and malformed IDs never send", async () => {
  const { calls, options } = fixture();
  await assert.rejects(deliver({ ...options, run: async args => {
    if (args[0] === "--claim") throw new Error("already claimed");
    return JSON.stringify([{ id }]);
  } }), /already claimed/);
  await assert.rejects(deliver({ ...options,
    run: async () => JSON.stringify([{ id: "../other" }]) }), /Invalid local/);
  assert.deepEqual(calls, []);
});

test("ambiguous send is marked failed, not retried", async () => {
  const { calls, options } = fixture();
  await assert.rejects(deliver({ ...options,
    session: { sessionId: "resident", send: async () => { throw new Error("lost connection"); } },
  }), /lost connection/);
  assert.deepEqual(calls, [
    ["--pending"], ["--claim", id], ["--record-request", id, "--request-state", "failed"],
  ]);
});

test("persistent claims prevent repeat turns on later polls", async () => {
  const { calls, options } = fixture();
  let claimed = false;
  options.run = async args => {
    calls.push(args);
    if (args[0] === "--claim") claimed = true;
    return args[0] === "--pending" ? JSON.stringify(claimed ? [] : [{ id }]) : "";
  };
  await deliver(options);
  await deliver(options);
  assert.equal(calls.filter(call => call[0] === "send").length, 1);
});
