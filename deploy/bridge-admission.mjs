import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { createInterface } from "node:readline";
import { createHash } from "node:crypto";

const helper = fileURLToPath(new URL("./Hold-PhotoHostBridge.ps1", import.meta.url));

// Fingerprint loaded functions (not the branch HEAD looked up after a deploy).
export function residentAdmission(...functions) {
  const source = [underAdmission, ...functions].map(fn => String(fn).replaceAll("\r\n", "\n")).join("\n");
  return { protocol: "photohost-window/1", functionSha256: createHash("sha256").update(source).digest("hex") };
}

export async function underAdmission(name, action, open = () => spawn("pwsh.exe",
  ["-NoLogo", "-NoProfile", "-File", helper, "-Bridge", name, "-CallerPid", String(process.pid)],
  { windowsHide: true, stdio: ["pipe", "pipe", "pipe"] })) {
  const child = open();
  const lines = createInterface({ input: child.stdout, crlfDelay: Infinity });
  const replies = lines[Symbol.asyncIterator]();
  let diagnostic = "", broken;
  child.stderr.setEncoding("utf8").on("data", chunk => { diagnostic = (diagnostic + chunk).slice(-2000); });
  child.stdin.on("error", error => { broken = error; });
  const closed = new Promise((resolve, reject) => {
    child.once("error", reject);
    child.once("close", resolve);
  });
  closed.catch(() => {}); // observed below even if the holder failed before the handshake
  const exchange = async promise => {
    let timer;
    try {
      return await Promise.race([promise, new Promise((_, reject) => {
        timer = setTimeout(() => {
          child.kill(); // only our pipe holder; durable obligations survive this exit
          reject(new Error("Maintenance holder timeout; reconcile before retrying."));
        }, 15000);
      })]);
    } finally { clearTimeout(timer); }
  };
  const check = () => {
    if (broken || child.exitCode !== null || child.signalCode !== null || child.stdin.destroyed) {
      throw new Error("Maintenance holder lost; reconcile the outstanding operation, never resend.");
    }
  };
  const mark = async key => {
    if (typeof key !== "string" || !/^[A-Za-z0-9_-]{1,100}$/.test(key)) throw new Error("Invalid operation key.");
    check();
    child.stdin.write(`operation ${key}\n`);
    if ((await exchange(replies.next())).value !== "recorded") throw new Error("Operation not recorded; no new send permitted.");
    check();
  };
  try {
    if ((await exchange(replies.next())).value !== "admitted") throw new Error(`Maintenance admission refused: ${diagnostic || "no grant"}`);
    check();
    const value = await action({ check, mark });
    check();
    child.stdin.end("finished\n");
    if (await exchange(closed) !== 0) throw new Error("Completion receipt lost; inspect the retained operation.");
    return value;
  } finally {
    if (!child.stdin.destroyed && !child.stdin.writableEnded) child.stdin.end();
    lines.close();
    await exchange(closed);
  }
}
