# Tower overlay

This is a deployment example for an existing Keystone installation. It assumes an Unraid host with NVIDIA Container Toolkit, an adopted Keystone AIO data directory, Ollama and a Mac with SSH access. The optional Sleep tab expects an existing Crib Watch logger and Home Assistant bridge. The relay dashboard expects go2rtc, MediaMTX and matching stream names. Missing services leave those panels unavailable.

## Configure a private copy

Copy this directory outside your Git checkout. The addresses and 24-digit camera IDs are examples. Replace them consistently throughout that copy, including tests and both sides of the caption relay. Keep your adapted files private. The six IDs ending in 1 through 6 represent the crop, doorbell, panorama, side view, home crib and travel crib. The controller, ONVIF relay, Keystone, Docker host, Scrypted and AI Port use 192.0.2.1 through 192.0.2.6 respectively. Replace the 198.51.100.0/29 Ollama network too. Check the data mount, model paths, network names and camera profiles before starting.

Run `docker compose -f keystone.compose.yaml config -q` then `docker compose -f keystone.compose.yaml up -d --build` on the server. Open `Keystone Dashboard.command` on the Mac. The local dashboard listens on loopback port 8088. Recognition uses CUDA, with CLIP on CPU to leave GPU memory for local captioning. The build checks its integration points against the pinned upstream image.

External captioning and historical imports default off. Enabling live Luna sends outdoor event images to OpenAI and consumes Codex quota. Check the camera allowlists independently before enabling either relay. Do not run the historical scripts without reviewing the example cutoff, data sharing and local model requirements. The camera relay and Crib Watch are separate services.

## Updates and recovery

Run `bash update.sh --check` for a release and health check. Use `--test` to build and run isolated synthetic route and recognition tests without deploying. Schedule `bash update.sh` daily on the Docker host. It uses the official stable release feed, accepts newer patch versions in the installed series, pins the pulled digest and builds the private overlay. Only Keystone is recreated. A build failure leaves the running service untouched. After a failed health check, it restores the previous image configuration and pauses future upgrades. Health requires Protect, search, four CUDA recognition sessions and the virtual AI Port disabled.

Keep backups of /data before enabling automatic upgrades. Image rollback cannot undo a database migration. Touch `.pause-keystone` to pause, remove it to resume. Recovery files are in the separate hidden update directory printed by each run. To revert manually restore previous.yaml to keystone.compose.yaml and previous.Dockerfile to keystone/Dockerfile, then run Compose up with --no-build. Watch disk space for retained images and staging directories.

## Upstream changes

Run `bash tower/sync.sh OWNER/keystone` on a Mac with GitHub CLI access. It syncs main from seeARMS, then merges main into codex/tower. A conflict stops the merge. Resolve it on the fork branch without force-pushing. This sync never deploys a moving Git branch to Docker.

For an upstream contribution, fetch upstream, create a branch from upstream/main and port one generally useful change with its tests. Target seeARMS/keystone main. Keep home automation, private routing and local deployment choices on the fork. Changes to the overlay itself require review and a separate rollout to the private copy.
