import { fork } from "node:child_process";
import { mkdirSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname } from "node:path";

// Roam's exit code when it asks to be started again.
const RESTART = 75;

// Roam reads the owner's files from ~/.config/pi. The link puts them in the app's config folder.
const ownerFiles = `${homedir()}/.config/pi`;
mkdirSync(dirname(ownerFiles), { recursive: true, mode: 0o700 });
rmSync(ownerFiles, { force: true });
symlinkSync("/config", ownerFiles);

// An agent's commands get Roam's environment, and a model may print it. The plugin reads the
// token from this file, so Roam runs without the token variables.
const tokenFile = "/run/pi-roam-app/supervisor-token";
mkdirSync(dirname(tokenFile), { recursive: true, mode: 0o700 });
writeFileSync(tokenFile, process.env.SUPERVISOR_TOKEN ?? "", { mode: 0o600 });
const { SUPERVISOR_TOKEN: _token, HASSIO_TOKEN: _oldToken, ...env } = process.env;
env.SUPERVISOR_TOKEN_FILE = tokenFile;

let stopping = false;
let server;
for (const signal of ["SIGINT", "SIGTERM"]) {
	process.on(signal, () => {
		stopping = true;
		server.kill("SIGTERM");
	});
}

function start() {
	// The IPC channel of fork() tells Roam that something starts it again. Without it, Roam refuses
	// a restart from its page, and it prints an owner link to the log.
	server = fork("/usr/local/bin/pi-roam", ["server"], { env });
	server.on("exit", (code) => {
		if (code === RESTART && !stopping) start();
		else process.exit(code ?? 1);
	});
}
start();
