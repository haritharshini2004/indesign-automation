const { app, BrowserWindow, dialog } = require("electron");
const { spawn, execSync } = require("child_process");
const http = require("http");
const net = require("net");
const fs = require("fs");
const path = require("path");

let mainWindow = null;
let backendProcess = null;

function findFreePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address();
      server.close(() => resolve(port));
    });
  });
}

function getBackendExecutable() {
  if (app.isPackaged) {
    return path.join(process.resourcesPath, "backend", "backend_server.exe");
  }
  return path.join(__dirname, "backend_dist", "backend_server", "backend_server.exe");
}

function waitForHealth(url, timeoutMs = 45000) {
  const startedAt = Date.now();
  return new Promise((resolve, reject) => {
    const attempt = () => {
      const req = http.get(url, (res) => {
        res.resume();
        if (res.statusCode === 200) {
          resolve();
        } else if (Date.now() - startedAt > timeoutMs) {
          reject(new Error(`Backend returned status ${res.statusCode}`));
        } else {
          setTimeout(attempt, 350);
        }
      });
      req.on("error", () => {
        if (Date.now() - startedAt > timeoutMs) {
          reject(new Error("Backend server timed out starting up."));
        } else {
          setTimeout(attempt, 350);
        }
      });
    };
    attempt();
  });
}

function stopBackend() {
  if (!backendProcess || backendProcess.killed) return;
  try {
    if (process.platform === "win32") {
      execSync(`taskkill /pid ${backendProcess.pid} /T /F`, { stdio: "ignore" });
    } else {
      backendProcess.kill("SIGTERM");
    }
  } catch {
    // Process already exited
  }
  backendProcess = null;
}

async function createWindow() {
  const exePath = getBackendExecutable();
  if (!fs.existsSync(exePath)) {
    dialog.showErrorBox(
      "Missing Backend Executable",
      `Could not find backend_server.exe at:\n${exePath}`
    );
    app.quit();
    return;
  }

  const port = await findFreePort();
  const storageRoot = path.join(app.getPath("userData"), "storage");
  const uploadsDir = path.join(storageRoot, "uploads");
  const jobsDir = path.join(storageRoot, "jobs");
  fs.mkdirSync(uploadsDir, { recursive: true });
  fs.mkdirSync(jobsDir, { recursive: true });

  const dbPath = path.join(storageRoot, "reconstruction.db").replace(/\\/g, "/");
  const env = {
    ...process.env,
    DOC_RECON_STORAGE_DIR: storageRoot,
    DOC_RECON_UPLOADS_DIR: uploadsDir,
    DOC_RECON_JOBS_DIR: jobsDir,
    DOC_RECON_DATABASE_URL: `sqlite:///${dbPath}`,
  };

  backendProcess = spawn(exePath, ["--host", "127.0.0.1", "--port", String(port)], {
    env,
    windowsHide: true,
    stdio: "ignore",
  });

  backendProcess.on("exit", (code) => {
    if (code && mainWindow) {
      dialog.showErrorBox("Backend Stopped", `Backend exited unexpectedly (code ${code}).`);
    }
  });

  const baseUrl = `http://127.0.0.1:${port}`;
  try {
    await waitForHealth(`${baseUrl}/api/health`);
  } catch (err) {
    stopBackend();
    dialog.showErrorBox("Startup Error", err.message);
    app.quit();
    return;
  }

  mainWindow = new BrowserWindow({
    width: 1360,
    height: 880,
    title: "Document Reconstruction Studio",
    autoHideMenuBar: true,
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
    },
  });

  await mainWindow.loadURL(baseUrl);
  mainWindow.on("closed", () => {
    mainWindow = null;
  });
}

app.whenReady().then(createWindow);

app.on("window-all-closed", () => {
  stopBackend();
  app.quit();
});

app.on("will-quit", () => {
  stopBackend();
});
