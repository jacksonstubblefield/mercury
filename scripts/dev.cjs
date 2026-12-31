// `npm run dev`: Vite (the UI, with hot reload) plus Electron, which starts the backend.
//
// Ports come from the environment, so a second copy (say, from a git worktree) can run next to the first:
//   MERCURY_UI_PORT  Vite             (default 5173)
//   MERCURY_PORT     the backend      (default 8765)
// A second copy also needs its own MERCURY_DATA_DIR: the default is your real ~/.mercury, and a second
// backend on it would mark the running sessions failed. With MERCURY_DATA_DIR set, Electron gets its own
// profile there too; otherwise its single-instance lock just focuses the Mercury that's already open.
const { spawn } = require("node:child_process");
const path = require("node:path");
const { ROOT } = require("./lib.cjs");

const uiPort = process.env.MERCURY_UI_PORT || "5173";
const backendPort = process.env.MERCURY_PORT || "8765";
const env = { ...process.env, MERCURY_UI_PORT: uiPort, MERCURY_PORT: backendPort };

let electron = "electron . --dev";
if (process.env.MERCURY_DATA_DIR) {
  electron += ` "--user-data-dir=${path.join(process.env.MERCURY_DATA_DIR, "electron")}"`;
}

const pkg = require.resolve("concurrently/package.json", { paths: [ROOT] });
const bin = path.join(path.dirname(pkg), require(pkg).bin.concurrently);
const args = [
  bin,
  "-k",
  "-n",
  "ui,app",
  "-c",
  "magenta,cyan",
  "npm --prefix frontend run dev",
  `wait-on tcp:127.0.0.1:${uiPort} && ${electron}`,
];
console.log(`> UI on :${uiPort}, backend on :${backendPort}`);
const child = spawn(process.execPath, args, { cwd: ROOT, env, stdio: "inherit" });
child.on("exit", (code) => process.exit(code ?? 1));
