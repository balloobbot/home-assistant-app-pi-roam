import { fork } from "node:child_process";
import { mkdirSync, rmSync, symlinkSync } from "node:fs";
import { homedir } from "node:os";
import { dirname } from "node:path";

// Roam's exit code when it asks to be started again.
const RESTART = 75;

// Roam reads the owner's files from ~/.config/pi. The link puts them in the app's config folder.
const ownerFiles = `${homedir()}/.config/pi`;
mkdirSync(dirname(ownerFiles), { recursive: true, mode: 0o700 });
rmSync(ownerFiles, { force: true });
symlinkSync("/config", ownerFiles);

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
	server = fork("/usr/local/bin/pi-roam", ["server"]);
	server.on("exit", (code) => {
		if (code === RESTART && !stopping) start();
		else process.exit(code ?? 1);
	});
}
start();
