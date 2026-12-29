# Pi Roam for Home Assistant

An app repository for Home Assistant OS. It holds one app: [Pi Roam](https://github.com/earendil-works/pi/tree/main/apps/roam), Earendil's agent server, opened from the Home Assistant sidebar.

> [!WARNING]
> This is an experiment. It has no sandbox. An agent has a shell in the app's container, with the Supervisor token and write access to your Home Assistant configuration. An agent can change or break your Home Assistant. Only admins can open the app. Make a backup first.

## Install

You need Home Assistant OS on `amd64` or `aarch64`.

1. Add this repository to the app store: `https://github.com/balloobbot/home-assistant-app-pi-roam`
2. Install **Pi Roam**. Your device builds the image, so this takes some minutes and about 1 GB of disk space.
3. Start the app and turn on **Show in sidebar**.

[DOCS.md](pi_roam/DOCS.md) tells you how to use it.

## Develop

Build and run the image without Home Assistant:

```shell
podman build -t pi-roam-app pi_roam
mkdir -p dev/out/{data,config,homeassistant}
podman run --rm -e SUPERVISOR_TOKEN=fake -v ./dev/out/data:/data -v ./dev/out/config:/config -v ./dev/out/homeassistant:/homeassistant pi-roam-app
```

The Supervisor passes no build arguments of its own to choose the contents. To change them, edit the `ARG` defaults in the [Dockerfile](pi_roam/Dockerfile):

| Argument | Contents |
| --- | --- |
| `PI_ROAM_PACKAGES` | What npm installs: `@earendil-works/pi-roam@<version>`, or the URLs of tarballs, with a space between them. |
| `PLUGIN_REF` | The branch, tag or commit of [pi-roam-home-assistant](https://github.com/balloobbot/pi-roam-home-assistant). |

For tarballs, list Roam's tarball and one for each other changed `@earendil-works` package. Keep the versions that Roam asks for. With another version, npm installs the package from the registry next to yours. Give changed tarballs a new URL, or the build uses the old ones from its cache.

`dev/ha.py` tests the app on a real system through the HTTP API. It needs [uv](https://docs.astral.sh/uv/) and a JSON file with the `url` of the system and a long-lived access `token` of an admin. Name the file with `--access` or in `HA_ACCESS`.

```shell
dev/ha.py info        # versions, architecture, free disk and memory; changes nothing
dev/ha.py install     # add this repository, install or rebuild the app, start it, print its log
dev/ha.py open        # open the app in a headless browser; save a screenshot, the console and failed requests
dev/ha.py check       # use the app with a real model and restart it; print PASS or FAIL for each step
dev/ha.py logs
dev/ha.py uninstall   # remove the app, its data and the repository
dev/test_ha.py        # test the tool against a fake Home Assistant
```

`check` needs a model behind an OpenAI compatible endpoint: `--model-url`, `--model-id` and `--model-key-file`. Add `--model-reasoning` if the model can reason. The command adds the provider on Pi Roam's page if no provider has the host of that address, and leaves it there. It sends five prompts, only to that model, and they only read. It restarts Pi Roam and the app, so running sessions pause. A failed step gives exit code 1. The screenshots can show the location of the system.

`--access`, `--url` and `--branch` come before the command. `--url` replaces the address in the file. For HTTPS, give an `https://` URL, and `--insecure` for a self-signed certificate. If the browser is missing, run `uv run --with 'playwright==1.66.*' playwright install chromium-headless-shell`.
