# Troubleshooting

## It says the hub cannot be resolved

Set these manually in `config.json`:

- `hub_id`
- `hub_host`
- `hub_port`

## It says RATLS token failed

Your capture may be stale or missing auth headers.

Make a fresh capture from your own logged-in Arlo session.

## It says connection refused

The local API may not be open yet.

Try:

- Do not use `--skip-cloud-open`.
- Increase `cloud_open_retry_count`.
- Make sure the computer and hub are on the same LAN.

## Clips download but do not import

Check `arlo_cameras.camera_serials`.

If the camera serial is not mapped, the bridge skips it on purpose.

## It downloads the same clip again

Use the poller, not only the downloader.

The poller keeps a state file so it knows what it already handled.

