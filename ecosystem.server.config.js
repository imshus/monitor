// pm2 config for the Linux SERVER (behind nginx with HTTPS). For this computer use ecosystem.config.js instead.
// Runs gunicorn with 1 worker (the login limit and signup cache are in memory) on 127.0.0.1:<PORT>.
// PORT comes from .env; without it 7000 is used, the port nginx sends monitor.mrpscan.com to.
// Settings come only from .env next to this file. LOCAL_HTTP and LOCAL_NO_AUTH are always switched off here,
// even if they are in .env or in the shell, so the login cookie stays Secure and the password is always asked.
//   Start:  pm2 start ecosystem.server.config.js && pm2 save
//   After changing .env:  pm2 delete mrpscan-monitor && pm2 start ecosystem.server.config.js && pm2 save
const fs = require("fs");
const path = require("path");

const settings = {};
const envFile = path.join(__dirname, ".env");
if (fs.existsSync(envFile)) {
  for (const raw of fs.readFileSync(envFile, "utf8").split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith("#") || !line.includes("=")) continue;
    const i = line.indexOf("=");
    const value = line.slice(i + 1).trim();
    if (value) settings[line.slice(0, i).trim()] = value;
  }
}

const venvPython = path.join(__dirname, ".venv", "bin", "python");
const port = /^\d{2,5}$/.test(settings.PORT || "") ? settings.PORT : "7000";

module.exports = {
  apps: [
    {
      name: "mrpscan-monitor",
      cwd: __dirname,
      script: fs.existsSync(venvPython) ? venvPython : "python3",
      args: `-m gunicorn -w 1 --threads 4 -b 127.0.0.1:${port} app:app`,
      interpreter: "none",
      autorestart: true,
      max_restarts: 10,
      restart_delay: 3000,
      env: { ...settings, LOCAL_HTTP: "0", LOCAL_NO_AUTH: "0", PYTHONUNBUFFERED: "1" },
    },
  ],
};
