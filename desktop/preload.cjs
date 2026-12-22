// Minimal, explicit bridge between the UI and the desktop shell.
const { contextBridge, ipcRenderer, webUtils } = require("electron");

contextBridge.exposeInMainWorld("mercury", {
  pickFolder: () => ipcRenderer.invoke("mercury:pick-folder"),
  pickFiles: () => ipcRenderer.invoke("mercury:pick-files"),
  // A dropped file's path on disk (File.path is gone in current Electron); "" if it has none.
  pathForFile: (file) => webUtils.getPathForFile(file),
  openExternal: (url) => ipcRenderer.invoke("mercury:open-external", url),
  openInVSCode: (file, folder) => ipcRenderer.invoke("mercury:open-in-vscode", file, folder),
  // Agent session notifications: show one, and hear when the user clicks one.
  notify: (n) => ipcRenderer.send("mercury:notify", n),
  onOpenRun: (callback) => {
    const listener = (_event, target) => callback(target);
    ipcRenderer.on("mercury:open-run", listener);
    return () => ipcRenderer.removeListener("mercury:open-run", listener);
  },
});
