# Configuration Guide

Copy `config.example.json` to `config.json`.

Do not commit `config.json`.

## Main Paths

`inbound_dir`

Where finished clips should be copied. Your own app can watch this folder.

`arlo_local_storage.download_root`

Where the bridge stores raw downloads before importing them.

## Arlo Files

`arlo_local_storage.capture_path`

Your private Arlo request capture JSONL.

`arlo_local_storage.cloud_template_capture_path`

Optional older capture with good `devices/notify` request bodies.

`arlo_local_storage.client_pem_path`

Your private RATLS client certificate PEM.

## Hub Settings

Set these from your own hub:

- `hub_id`
- `hub_host`
- `hub_port`
- `hub_xcloud_id`

On macOS, the script can try `dns-sd` discovery. If discovery fails, set the host and port yourself.

## Camera Serial Map

Each Arlo clip belongs to a camera serial.

Add known cameras here:

```json
"camera_serials": {
  "ARLO_CAMERA_SERIAL_1": {
    "name": "Front Yard",
    "slug": "front-yard",
    "inbound_subdir": "arlo/front-yard"
  }
}
```

Unknown serials are skipped so the bridge does not mix cameras by mistake.

