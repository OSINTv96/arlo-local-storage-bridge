# Arlo Local Storage Bridge

This repo helps you pull saved Arlo SmartHub/Base Station local-storage clips into your own folder or security app.

The hard parts this helps with are:

1. Getting Arlo local storage clips from the base station.
2. Dealing with Arlo cloud auth/captured requests.
3. Using the RATLS client certificate.
4. Polling without downloading the same clip twice.
5. Handling failures, retries, unknown camera serials, and setup mistakes.

## What This Is

This is a small bridge for Arlo local storage.

It can:

- Ask the Arlo cloud to wake/open the hub local-storage API.
- Get a fresh RATLS token.
- Talk to the hub on your LAN using your client certificate.
- List and download clips.
- Copy new clips into an `inbound` folder for another app to process.
- Remember clips it already handled.

## What This Is Not

This is not a full security app.

It does not include:

- My private security app.
- My Arlo account data.
- My hub IDs, camera serials, phone numbers, or paths.
- A bypass for Arlo login.

You must use your own Arlo account, hub, capture file, and RATLS certificate.

## Requirements

- Python 3.10 or newer.
- An Arlo SmartHub/Base Station with local storage enabled.
- The hub and this computer on the same LAN.
- A private Arlo request capture JSONL file.
- A private RATLS client certificate PEM file.
- Optional on macOS: `dns-sd` for hub discovery.

## Compatibility

Tested with the Arlo VMB4540 SmartHub only.

Other Arlo hubs may work if they use the same local-storage API:

- `_arlo-ls._tcp`
- `/hmsls/list`
- `/hmsls/playback`
- RATLS token/certificate flow

## Quick Start

```bash
cp config.example.json config.json
```

Edit `config.json`.

Set:

- `inbound_dir`
- `arlo_local_storage.capture_path`
- `arlo_local_storage.client_pem_path`
- `arlo_local_storage.hub_id`
- `arlo_local_storage.hub_host`
- `arlo_local_storage.hub_port`
- `arlo_local_storage.hub_xcloud_id`
- `arlo_cameras.camera_serials`

List clips without downloading:

```bash
python scripts/arlo_local_storage_download.py \
  --capture /private/path/hmsls-capture.jsonl \
  --client-pem /private/path/ratls-client.pem \
  --hub-id YOUR_HUB_ID \
  --hub-host 192.0.2.10 \
  --hub-port 19351
```

Run one poll and import new clips:

```bash
python scripts/arlo_local_storage_poller.py --config config.json --once
```

Run forever:

```bash
python scripts/arlo_local_storage_poller.py --config config.json
```

## How The Folder Bridge Works

The poller downloads Arlo clips into a download folder first.

Then it copies known-camera clips into:

```text
inbound_dir / camera_inbound_subdir / clip.mp4
```

Your own app can watch that folder.

Example:

```text
/srv/security/inbound/arlo/front-yard/A123456789_001_20260531_120000.mp4
```

## Important Safety Note

Never publish these files:

- `config.json`
- Arlo request captures
- RATLS client certificates
- downloaded videos
- state files
- logs

Use `config.example.json` for GitHub.

## More Help

- [Configuration guide](docs/configuration.md)
- [Capture file notes](docs/capture-file-notes.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Security checklist](docs/security-checklist.md)
