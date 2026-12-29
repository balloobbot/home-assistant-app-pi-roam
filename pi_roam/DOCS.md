# Pi Roam

Pi Roam runs coding agents that work on your Home Assistant. You talk to them in the browser.

## Before you start

This app is an experiment, and it is for admins only.

- **There is no sandbox.** Agents run commands as root in the app's container.
- Agents can read and change your Home Assistant configuration folder and the share folder.
- Agents can call the Home Assistant API and control your devices. The app keeps the Supervisor token out of their environment, so a model does not print it by accident. An agent that looks for the token can still read it.
- What you and the agents write goes to the model provider that you choose.

Make a backup before you let an agent work.

## First steps

1. Start the app and open it from the sidebar. Home Assistant signs you in.
2. Add a model provider in Pi Roam's Settings.
3. Start a session. It works in your Home Assistant configuration folder, unless you choose another folder.

## Folders

| In the container | What it is |
| --- | --- |
| `/homeassistant` | Your Home Assistant configuration. New sessions start here. |
| `/share` | The share folder. |
| `/config` | Your own Pi Roam files. Home Assistant shows this folder as `/app_configs/<id>_pi_roam`. |
| `/data/home` | The home folder of Pi Roam and its agents: sessions, sign-ins, caches. |

You can put these files in the app's `/config` folder:

- `server/default/pi.json`: the settings of Pi Roam.
- `plugins/`: your own plugins.
- `AGENTS.md`, `mcp.json`, `skills/` and `prompts/`: instructions and tools for the agents.

Pi Roam refuses to start if other users can write to `/config`, its `server/default` folder or a plugin folder. The log then names the folder. Remove the write permission with `chmod go-w`.

## Why the files are not in one folder

Pi Roam can keep everything in one folder with `--dir`. This app uses the normal Linux layout instead, for two reasons:

- With `--dir`, your settings and plugins are in the private data folder. Then you cannot edit them from another app, and the agents cannot see them.
- Caches and logs have their own folders, so backups can skip them.

## Backups

Home Assistant stops the app while it makes a backup of it. Pi Roam's databases can break in a copy that is made while they are in use. Running sessions stop too.

The backup holds your sessions, sign-ins and the `/config` folder. It does not hold caches and logs. It also holds the image of the app, because your device built it. This makes each backup some hundreds of megabytes larger.

## Restarts

Use **Restart** on the app's page in Home Assistant, or on the Plugins page of Pi Roam. The command `pi-roam restart` in the container stops the app and does not start it again.

If you want Home Assistant to start the app again after a crash, turn on **Watchdog**.

## Known limits

- Port forwards of Pi Roam do not work through Home Assistant.
- You need a recent browser: Chrome 102, Safari 26.2 or Firefox 147, or newer.
