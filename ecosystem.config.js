// pm2 config for running the monitor on THIS computer (http://127.0.0.1:8000).
// Start:  pm2 start ecosystem.config.js     Logs: pm2 logs mrpscan-monitor
// run_local.py loads local-test.env and .env (both gitignored). Windows only, NOT for the server:
// on the server use ecosystem.server.config.js (or Docker).
const path = require("path");

module.exports = {
  apps: [
    {
      name: "mrpscan-monitor",
      script: path.join(__dirname, "run_local.py"),
      interpreter: path.join(__dirname, ".venv", "Scripts", "python.exe"),
      cwd: __dirname,
      autorestart: true,
      max_restarts: 10,
      restart_delay: 3000,
      env: { PYTHONUNBUFFERED: "1" },
    },
  ],
};
