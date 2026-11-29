import test from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { readFile } from "node:fs/promises";
import { createContext, SourceTextModule, SyntheticModule } from "node:vm";
import { underAdmission } from "./bridge-admission.mjs";
import { deliver as incident } from "../.github/extensions/health-incidents/bridge.mjs";
import { deliver as suggestion } from "../.github/extensions/suggestion-router/bridge.mjs";

// Use the real JS pipe protocol in both deliver() paths. The Windows harness separately drives the real holder.
const script = `
  const rl = require("node:readline").createInterface({input:process.stdin});
  const mode=process.argv[1];
  if(mode==="closed") process.exit(1);
  console.log("admitted");
  rl.on("line", line=>{
    if(line==="finished") process.exit(0);
    if(!/^operation [a-z0-9-]+$/.test(line)) process.exit(2);
    if(mode==="lost") process.exit(3);
    console.log("recorded");
  });
  rl.on("close",()=>process.exit(4));`;

for (const kind of ["incident","suggestion"]) {
  const id = "a".repeat(32);
  const calls = [];
  function invoke(mode, onSend) {
    let active = false;
    const guarded = value => { assert.equal(active, true); calls.push(value); };
    const options = {
      cwd:"checkout", branch:kind === "incident" ? "main" : "router",
      config:{enabled:true, wakeEnabled:true, sessionId:"pinned", workspacePath:"checkout", branch:"router"},
      session:{sessionId:"pinned",send:async()=>{ guarded("send"); await onSend?.(); }},
      attention:async()=>{guarded("attention");return {revision:1,due:false};},
      admit:(name,action)=>underAdmission(name, async guard=>{
        active=true;
        try { return await action(guard); } finally { active=false; }
      }, ()=>spawn(process.execPath,["-e",script,mode],{stdio:["pipe","pipe","pipe"]})),
      run:async cmd=>{
        const key=Array.isArray(cmd)?cmd[0]:cmd;
        guarded(key);
        if(key==="--pending") return JSON.stringify([{id}]);
        if(key==="wake") return {send_permitted:true,operation_key:`wake-1-${id}`};
      },
    };
    return (kind==="incident"?incident:suggestion)(options);
  }

  // Evaluate the actual pinned entrypoints in an isolated SDK, never join a real session, register
  // a real timer or run WSL. Their passive identity handlers also give main reference fingerprints.
  test(`${kind}: loaded entry refuses before WSL, HTTP or send`, { timeout: 10000 }, async t => {
    const extension = kind === "incident" ? "health-incidents" : "suggestion-router";
    const branch = kind === "incident" ? "main" : "router";
    let poll, tools, notify;
    const effects = [];
    const rejected = new Promise(resolve => { notify = resolve; });
    const deny = what => { effects.push(what); throw new Error(`unexpected ${what}`); };
    const vm = createContext({
      process: { cwd: () => "checkout", pid: process.pid }, URL, console: {error() {}},
      setInterval(fn) { poll = fn; }, fetch: () => deny("attention"), setTimeout, clearTimeout, AbortSignal,
    });
    const mocks = {
      "@github/copilot-sdk/extension": { joinSession: async opts => {
        tools = opts.tools;
        return { sessionId: "pinned", log: notify, send: () => deny("send") };
      }},
      "node:fs/promises": { readFile: async () => JSON.stringify({
        sessionId: "pinned", workspacePath: "checkout", branch, enabled: true, wakeEnabled: true,
      }) },
      "node:child_process": {
        execFile(cmd, _args, _options, cb) {
          if (cmd !== "git") deny("wsl");
          cb(null, {stdout: branch});
        },
        spawn(cmd) {
          if (cmd !== "pwsh.exe") deny("wsl");
          return spawn(process.execPath, ["-e", script, "closed"], {stdio: ["pipe", "pipe", "pipe"]});
        },
      },
    };
    const cache = new Map();
    async function link(specifier, parent) {
      const id = specifier.startsWith(".") ? new URL(specifier, parent.identifier).href : specifier;
      if (cache.has(id)) return cache.get(id);
      let mod;
      if (id.startsWith("file:")) {
        mod = new SourceTextModule(await readFile(new URL(id), "utf8"), {
          context: vm, identifier: id, initializeImportMeta: meta => { meta.url = id; },
        });
      } else {
        const values = mocks[id] ?? await import(id);
        mod = new SyntheticModule(Object.keys(values), function () {
          for (const [k,v] of Object.entries(values)) this.setExport(k,v);
        }, {context: vm, identifier: id});
      }
      cache.set(id, mod);
      return mod;
    }
    const root = await link(new URL(`../.github/extensions/${extension}/extension.mjs`, import.meta.url).href);
    await root.link(link);
    await root.evaluate();
    const identity = await tools[0].handler();
    assert.match(identity.residentAdmission.functionSha256, /^[0-9a-f]{64}$/);
    t.diagnostic(`${extension} ${identity.residentAdmission.protocol} ${identity.residentAdmission.functionSha256}`);
    poll();
    assert.match(await rejected, /admission refused/);
    if (kind === "suggestion") {
      await assert.rejects(tools[1].handler({command:"receipt", input:{operation_key:"existing"}}), /admission refused/);
    }
    assert.deepEqual(effects, []);
  });
  test(`${kind}: refused before first effect, lost operation acknowledgement never sends`,async()=>{
    calls.length=0;
    await assert.rejects(invoke("closed"),/admission refused/);
    assert.deepEqual(calls,[]);
    await assert.rejects(invoke("lost"),/not recorded/);
    assert.ok(!calls.includes("send"));
  });
  test(`${kind}: original transaction owns a delayed receipt; a fresh closed poll gets no grant`,async()=>{
    calls.length=0;
    let resume, started;
    const sent=new Promise(resolve=>{started=resolve;});
    const delay=new Promise(resolve=>{resume=resolve;});
    const running=invoke("open",async()=>{started();await delay;});
    await sent;
    try { await assert.rejects(invoke("closed"),/admission refused/); }
    finally { resume(); }
    await running;
    assert.deepEqual(calls,kind==="incident"?["--pending","--claim","send","--record-request"]:["attention","wake","send","wake_receipt"]);
  });
}
