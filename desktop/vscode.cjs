// "Open in VS Code" for changed files (IPC mercury:open-in-vscode in main.cjs).

const { execFile, spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

/** VS Code's executable, or null if it isn't installed. */
function findVSCode() {
  if (process.platform !== "win32") return "code"; // a shell script on PATH that spawn can run directly
  // bin\code.cmd sits next to Code.exe, which takes the same arguments. Run Code.exe itself: Node won't
  // spawn a .cmd without a shell, and a shell would need file names quoted against cmd's & and % rules.
  for (const dir of (process.env.PATH || "").split(path.delimiter)) {
    if (dir && fs.existsSync(path.join(dir, "code.cmd"))) {
      const exe = path.resolve(dir, "..", "Code.exe");
      if (fs.existsSync(exe)) return exe;
    }
  }
  const candidates = [
    process.env.LOCALAPPDATA && path.join(process.env.LOCALAPPDATA, "Programs", "Microsoft VS Code", "Code.exe"),
    process.env.ProgramFiles && path.join(process.env.ProgramFiles, "Microsoft VS Code", "Code.exe"),
  ];
  return candidates.find((p) => p && fs.existsSync(p)) || null;
}

const isFile = (p) => fs.existsSync(p) && fs.statSync(p).isFile();
const isDir = (p) => fs.existsSync(p) && fs.statSync(p).isDirectory();

/** `file` is somewhere under `folder` (case-insensitive on Windows, like path.relative). */
function isInside(file, folder) {
  const rel = path.relative(folder, file);
  return rel !== "" && !rel.startsWith("..") && !path.isAbsolute(rel);
}

/**
 * The arguments for VS Code, or an error. With `folder` (the project's folder) VS Code switches to
 * the window that has that folder open, or opens a new one with it, instead of putting the file in
 * whichever window was used last. Both must be existing absolute paths, so neither can pass as a flag.
 */
function vscodeArgs(file, folder) {
  if (typeof file !== "string" || !path.isAbsolute(file)) return { error: "Not a file path." };
  file = path.normalize(file);
  if (!isFile(file)) return { error: "That file doesn't exist any more." };
  if (typeof folder === "string" && path.isAbsolute(folder)) {
    folder = path.normalize(folder);
    if (isDir(folder) && isInside(file, folder)) return { args: [folder, file] };
  }
  return { args: [file] };
}

function spawnDirect(exe, args, env) {
  return new Promise((resolve) => {
    const child = spawn(exe, args, { detached: true, stdio: "ignore", env });
    child.once("error", (err) => resolve({ error: err }));
    child.once("spawn", () => {
      child.unref();
      resolve({});
    });
  });
}

// Start-Process goes through ShellExecute. Paths come in through the environment, so the script
// itself never contains them; each is quoted for Code.exe's command line (Windows paths can't
// contain '"', and trailing backslashes are doubled so they don't escape the closing quote).
const START_PROCESS = String.raw`
$a = $env:MERCURY_VSCODE_ARGS -split [char]10 | ForEach-Object { '"' + ($_ -replace '(\\+)$', '$1$1') + '"' }
Start-Process -FilePath $env:MERCURY_VSCODE_EXE -ArgumentList $a -ErrorAction Stop
`;

/**
 * Launches the way Explorer does. Needed when Code.exe is set to "Run as administrator"
 * (Properties > Compatibility, stored as RUNASADMIN): CreateProcess then fails with
 * ERROR_ELEVATION_REQUIRED, which Node reports as EACCES, while ShellExecute elevates it
 * (silently or with a UAC prompt, depending on the machine's UAC settings).
 */
function shellExecute(exe, args, env) {
  const encoded = Buffer.from(START_PROCESS, "utf16le").toString("base64");
  return new Promise((resolve) => {
    execFile(
      "powershell.exe",
      ["-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
      { env: { ...env, MERCURY_VSCODE_EXE: exe, MERCURY_VSCODE_ARGS: args.join("\n") }, windowsHide: true, timeout: 30000 },
      (err, _stdout, stderr) => resolve(err ? { error: new Error(String(stderr).trim().split(/\r?\n/)[0] || err.message) } : {}),
    );
  });
}

/** Resolves to {} once VS Code has started, or { error }. */
async function openInVSCode(file, folder) {
  const { args, error } = vscodeArgs(file, folder);
  if (error) return { error };
  const exe = findVSCode();
  if (!exe) return { error: "VS Code isn't installed, or its `code` command isn't on PATH." };
  const env = { ...process.env };
  delete env.ELECTRON_RUN_AS_NODE; // would make Code.exe run as plain Node
  let res = await spawnDirect(exe, args, env);
  if (res.error?.code === "EACCES" && process.platform === "win32") res = await shellExecute(exe, args, env);
  return res.error ? { error: `Couldn't start VS Code: ${res.error.message}` } : {};
}

module.exports = { findVSCode, vscodeArgs, openInVSCode };
