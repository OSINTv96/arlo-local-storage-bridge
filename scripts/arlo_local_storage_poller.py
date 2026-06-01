#!/usr/bin/env python3

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / "config.json"
DEFAULT_DOWNLOAD_ROOT = ROOT / "state" / "arlo-local-storage-downloads"
DEFAULT_STATE_PATH = ROOT / "state" / "arlo-local-storage-poller.json"
DEFAULT_STATUS_PATH = ROOT / "runtime" / "arlo-local-storage-poller-status.json"
DEFAULT_LOG_PATH = ROOT / "logs" / "arlo-local-storage-poller.jsonl"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def string_like(value: Any) -> str:
    return str(value or "").strip()


def slugify(value: str) -> str:
    normalized = "".join(char.lower() if char.isalnum() else "-" for char in string_like(value))
    compact = "-".join(part for part in normalized.split("-") if part)
    return compact or "camera"


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp_path.replace(path)


def append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, sort_keys=True) + "\n")


def safe_write_json_atomic(path: Path, payload: dict[str, Any]) -> bool:
    try:
        write_json_atomic(path, payload)
        return True
    except Exception as exc:
        print(f"failed writing {path}: {exc}", file=sys.stderr)
        return False


def safe_append_jsonl(path: Path, payload: dict[str, Any]) -> bool:
    try:
        append_jsonl(path, payload)
        return True
    except Exception as exc:
        print(f"failed appending {path}: {exc}", file=sys.stderr)
        return False


def load_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return dict(default)
    except json.JSONDecodeError:
        return dict(default)
    return parsed if isinstance(parsed, dict) else dict(default)


def safe_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def safe_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    text = string_like(value).lower()
    if not text:
        return default
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def parse_iso_datetime(value: Any) -> datetime | None:
    text = string_like(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def poll_date_range(
    state: dict[str, Any],
    *,
    catchup_days: int,
    now: datetime | None = None,
) -> tuple[str, str]:
    now_local = (now or datetime.now().astimezone()).astimezone()
    end_date = now_local.strftime("%Y%m%d")
    start_date = end_date
    if safe_int(state.get("consecutiveFailureCount"), 0) > 0:
        last_success = parse_iso_datetime(state.get("lastSuccessfulPollAt"))
        if last_success is not None:
            local_tz = now_local.tzinfo
            start_local = last_success.astimezone(local_tz)
            earliest = now_local - timedelta(days=max(0, catchup_days - 1))
            if start_local < earliest:
                start_local = earliest
            start_date = start_local.strftime("%Y%m%d")
    return start_date, end_date


def arlo_filename_timestamp(filename: str) -> float | None:
    parts = Path(filename).stem.split("_", 3)
    if len(parts) != 4:
        return None
    _serial, _number, recorded_date, clip_tag = parts
    if len(recorded_date) != 8 or not recorded_date.isdigit():
        return None
    if len(clip_tag) < 6 or not clip_tag[:6].isdigit():
        return None
    try:
        parsed = datetime.strptime(recorded_date + clip_tag[:6], "%Y%m%d%H%M%S")
    except ValueError:
        return None
    return time.mktime(parsed.timetuple())


def arlo_camera_config(config: dict[str, Any]) -> dict[str, Any]:
    raw = config.get("arlo_cameras")
    if isinstance(raw, dict):
        return raw
    legacy = config.get("arlo_usb_import", {})
    return legacy if isinstance(legacy, dict) else {}


def camera_metadata(config: dict[str, Any], device_id: str) -> dict[str, Any] | None:
    arlo_config = arlo_camera_config(config)
    serial_map = arlo_config.get("camera_serials", {})
    if not isinstance(serial_map, dict):
        return None
    serial = string_like(device_id).upper()
    raw_camera = serial_map.get(serial)
    if not isinstance(raw_camera, dict):
        return None
    name = (
        string_like(raw_camera.get("name"))
        or string_like(raw_camera.get("camera_name"))
        or serial
    )
    configured_slug = string_like(raw_camera.get("slug")) or string_like(raw_camera.get("camera_slug"))
    slug = slugify(configured_slug or name)
    inbound_base = (
        string_like(raw_camera.get("inbound_subdir"))
        or string_like(arlo_config.get("default_inbound_subdir"))
        or "arlo-usb"
    ).strip("/")
    relative = Path(inbound_base) / slug
    if relative.is_absolute() or ".." in relative.parts:
        raise RuntimeError(f"unsafe Arlo inbound subdir for {serial}")
    return {
        "serial": serial,
        "name": name,
        "slug": slug,
        "relativeInbound": relative.as_posix(),
    }


def arlo_clip_key(device_id: str, filename: str, created_date: Any = None) -> str:
    return f"{string_like(device_id).upper()}:{string_like(filename)}:{string_like(created_date)}".upper()


def known_camera_serials(config: dict[str, Any]) -> set[str]:
    arlo_config = arlo_camera_config(config)
    serial_map = arlo_config.get("camera_serials", {})
    if not isinstance(serial_map, dict):
        return set()
    return {string_like(serial).upper() for serial in serial_map if string_like(serial)}


def _clip_key_device_id(key: str) -> str:
    return string_like(key).split(":", 1)[0].upper()


def downloader_skip_known_clip_keys(
    state: dict[str, Any],
    known_device_ids: set[str],
    *,
    import_existing: bool = False,
) -> list[str]:
    seen = state_mapping(state, "seenClips")
    skip_keys: list[str] = []
    for key, raw_entry in seen.items():
        entry = raw_entry if isinstance(raw_entry, dict) else {}
        device_id = string_like(entry.get("deviceId")).upper() or _clip_key_device_id(key)
        status = string_like(entry.get("status"))
        if device_id in known_device_ids and status == "unknown-camera-serial":
            continue
        if import_existing and device_id in known_device_ids and status == "skipped-existing":
            continue
        skip_keys.append(key)
    return skip_keys


def state_mapping(state: dict[str, Any], key: str) -> dict[str, Any]:
    value = state.setdefault(key, {})
    if not isinstance(value, dict):
        value = {}
        state[key] = value
    return value


def remember_unknown_serial(state: dict[str, Any], device_id: str, filename: str) -> None:
    serial = string_like(device_id).upper() or "UNKNOWN"
    unknowns = state_mapping(state, "unknownSerials")
    entry = unknowns.setdefault(serial, {})
    if not isinstance(entry, dict):
        entry = {}
        unknowns[serial] = entry
    entry["lastSeenAt"] = now_iso()
    entry["lastFilename"] = filename
    entry["count"] = int(entry.get("count", 0) or 0) + 1


def remember_seen_clip(
    state: dict[str, Any],
    *,
    device_id: str,
    filename: str,
    created_date: Any = None,
    status: str,
    max_entries: int = 5000,
) -> None:
    key = arlo_clip_key(device_id, filename, created_date)
    if not key.strip(":"):
        return
    seen = state_mapping(state, "seenClips")
    seen[key] = {
        "seenAt": now_iso(),
        "deviceId": string_like(device_id).upper(),
        "filename": string_like(filename),
        "createdDate": created_date,
        "status": status,
    }
    if len(seen) <= max_entries:
        return
    for stale_key, _entry in sorted(
        seen.items(),
        key=lambda item: string_like(item[1].get("seenAt")) if isinstance(item[1], dict) else "",
    )[: max(0, len(seen) - max_entries)]:
        seen.pop(stale_key, None)


def downloader_config(config: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    raw = config.get("arlo_local_storage", {})
    if not isinstance(raw, dict):
        raw = {}
    arlo_cameras = arlo_camera_config(config)
    hubs = raw.get("hubs", arlo_cameras.get("hubs", {}))
    if not isinstance(hubs, dict):
        hubs = {}
    hub_id = args.hub_id or string_like(raw.get("hub_id"))
    if not hub_id and len(hubs) == 1:
        hub_id = next(iter(hubs))
    hub = hubs.get(hub_id, {}) if hub_id else {}
    if not isinstance(hub, dict):
        hub = {}
    return {
        "capture": Path(args.capture or string_like(raw.get("capture_path"))),
        "clientPem": Path(args.client_pem or string_like(raw.get("client_pem_path"))),
        "cloudTemplateCapture": Path(args.cloud_template_capture or string_like(raw.get("cloud_template_capture_path"))) if (args.cloud_template_capture or string_like(raw.get("cloud_template_capture_path"))) else None,
        "hubId": hub_id,
        "hubHost": args.hub_host or string_like(raw.get("hub_host")) or string_like(hub.get("lan_name")) or string_like(hub.get("last_seen_ip")),
        "hubPort": safe_int(args.hub_port or raw.get("hub_port") or hub.get("local_storage_port"), 0),
        "hubXcloudId": args.hub_xcloud_id or string_like(raw.get("hub_xcloud_id")) or string_like(hub.get("xcloud_id")),
        "downloadRoot": Path(args.download_root or string_like(raw.get("download_root")) or DEFAULT_DOWNLOAD_ROOT),
        "intervalSeconds": max(1, safe_int(args.interval_seconds or raw.get("poll_interval_seconds"), 10)),
        "skipCloudOpen": bool(args.skip_cloud_open or raw.get("skip_cloud_open", False)),
        "cloudOpenRefreshSeconds": max(0, safe_int(raw.get("cloud_open_refresh_seconds"), 300)),
        "cloudOpenRetryCount": max(0, safe_int(raw.get("cloud_open_retry_count"), 1)),
        "cloudOpenRetryDelaySeconds": max(0, safe_int(raw.get("cloud_open_retry_delay_seconds"), 15)),
        "seenClipMaxEntries": max(100, safe_int(raw.get("seen_clip_max_entries"), 5000)),
        "catchupDays": max(1, safe_int(raw.get("catchup_days"), 2)),
    }


def arlo_alert_config(config: dict[str, Any]) -> dict[str, Any]:
    raw_local = config.get("arlo_local_storage", {})
    if not isinstance(raw_local, dict):
        raw_local = {}
    raw_alert = raw_local.get("alert", {})
    if not isinstance(raw_alert, dict):
        raw_alert = {}
    raw_cloud = config.get("cloud_backup", {})
    if not isinstance(raw_cloud, dict):
        raw_cloud = {}
    raw_cloud_alert = raw_cloud.get("auth_alert", {})
    if not isinstance(raw_cloud_alert, dict):
        raw_cloud_alert = {}
    return {
        "enabled": safe_bool(raw_alert.get("enabled"), safe_bool(raw_cloud_alert.get("enabled"), False)),
        "failureThreshold": max(
            1,
            safe_int(
                raw_alert.get("failure_count_threshold", raw_alert.get("failure_threshold")),
                3,
            ),
        ),
        "recipient": string_like(raw_alert.get("recipient")) or string_like(raw_cloud_alert.get("recipient")),
        "clientPath": string_like(raw_alert.get("client_path")) or string_like(raw_cloud_alert.get("client_path")),
        "timeoutSeconds": max(1, safe_int(raw_alert.get("timeout_seconds"), safe_int(raw_cloud_alert.get("timeout_seconds"), 120))),
        "cooldownSeconds": max(0, safe_int(raw_alert.get("cooldown_seconds"), safe_int(raw_cloud_alert.get("cooldown_seconds"), 3600))),
        "recoveryEnabled": safe_bool(raw_alert.get("recovery_enabled"), True),
    }


def arlo_alert_state(state: dict[str, Any]) -> dict[str, Any]:
    alerts = state.setdefault("alerts", {})
    if not isinstance(alerts, dict):
        alerts = {}
        state["alerts"] = alerts
    arlo_alerts = alerts.setdefault("arloLocalStorage", {})
    if not isinstance(arlo_alerts, dict):
        arlo_alerts = {}
        alerts["arloLocalStorage"] = arlo_alerts
    return arlo_alerts


def arlo_alert_error_summary(result: dict[str, Any]) -> str:
    for key in ("error", "downloadError", "partialDownloadError"):
        value = result.get(key)
        if isinstance(value, dict):
            text = string_like(value.get("error")) or string_like(value.get("reason"))
            local = value.get("local")
            if not text and isinstance(local, dict):
                list_status = local.get("list")
                if isinstance(list_status, dict):
                    text = string_like(list_status.get("reason")) or string_like(list_status.get("errorPreview"))
            if text:
                return " ".join(text.split())[:420]
        elif value:
            return " ".join(string_like(value).split())[:420]
    return "The Arlo local-storage downloader did not return usable clips."


def arlo_alert_message(result: dict[str, Any], *, event_type: str) -> str:
    if event_type == "recovered":
        return "\n".join(
            [
                "ARLO LOCAL STORAGE RECOVERED",
                "Arlo clips are feeding into the inbound folder again.",
                f"Hub: {string_like(result.get('hubHost')) or 'unknown'}",
                f"Checked: {string_like(result.get('finishedAt')) or now_iso()}",
            ]
        )
    return "\n".join(
        [
            "!!! ARLO LOCAL STORAGE ALERT !!!",
            "Arlo is not feeding clips to the inbound folder.",
            f"Failures in a row: {safe_int(result.get('consecutiveFailureCount'), 0)}",
            f"Hub: {string_like(result.get('hubHost')) or 'unknown'}",
            f"Error: {arlo_alert_error_summary(result)}",
        ]
    )


def arlo_alert_request_id(result: dict[str, Any], *, event_type: str) -> str:
    fingerprint = hashlib.sha256(
        "\n".join(
            [
                event_type,
                string_like(result.get("hubId")),
                string_like(result.get("hubHost")),
                arlo_alert_error_summary(result),
                string_like(result.get("consecutiveFailureCount")),
                string_like(result.get("finishedAt")),
                string_like(result.get("alertActiveSince")),
            ]
        ).encode("utf-8")
    ).hexdigest()[:16]
    return f"arlo-local-storage:{event_type}:{fingerprint}"


def send_text_alert(alert: dict[str, Any], *, message: str, request_id: str) -> dict[str, Any]:
    client_path = string_like(alert.get("clientPath"))
    recipient = string_like(alert.get("recipient"))
    timeout_seconds = max(1, safe_int(alert.get("timeoutSeconds"), 120))
    command = [
        "/usr/bin/python3",
        client_path,
        "--timeout",
        str(timeout_seconds),
        "--request-id",
        request_id,
        "send_text",
        "--recipient",
        recipient,
        "--message",
        message,
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout_seconds + 5,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "requestId": request_id, "error": "text alert command timed out"}
    raw_response = (completed.stdout or completed.stderr or "").strip()
    response: dict[str, Any] = {}
    if raw_response:
        try:
            parsed = json.loads(raw_response)
            if isinstance(parsed, dict):
                response = parsed
        except json.JSONDecodeError:
            response = {"raw": raw_response}
    if completed.returncode != 0 or response.get("ok") is False:
        return {
            "ok": False,
            "requestId": request_id,
            "error": string_like(response.get("error")) or raw_response or f"text alert command exited {completed.returncode}",
        }
    return {
        "ok": True,
        "requestId": request_id,
        "transport": response.get("transport"),
        "delivery": response.get("delivery"),
    }


def maybe_send_arlo_alert(
    *,
    config: dict[str, Any],
    result: dict[str, Any],
    state: dict[str, Any],
) -> dict[str, Any] | None:
    alert = arlo_alert_config(config)
    status: dict[str, Any] = {
        "enabled": bool(alert.get("enabled")),
        "threshold": alert.get("failureThreshold"),
        "recipientConfigured": bool(alert.get("recipient")),
        "clientConfigured": bool(alert.get("clientPath")),
    }
    if not alert.get("enabled"):
        return status
    if not alert.get("recipient") or not alert.get("clientPath"):
        status["lastError"] = "missing alert recipient or client path"
        return status

    now_ts = time.time()
    alert_state = arlo_alert_state(state)
    failure_count = safe_int(result.get("consecutiveFailureCount"), 0)
    cooldown = safe_int(alert.get("cooldownSeconds"), 3600)
    last_sent_ts = float(alert_state.get("lastSentTs", 0) or 0)
    last_attempt_ts = float(alert_state.get("lastAttemptTs", 0) or 0)

    if result.get("ok"):
        if not alert_state.get("active"):
            return status
        result["alertActiveSince"] = alert_state.get("activeSince")
        alert_state["active"] = False
        alert_state["lastRecoveredAt"] = result.get("finishedAt") or now_iso()
        if not alert.get("recoveryEnabled"):
            status["recovered"] = True
            return status
        request_id = arlo_alert_request_id(result, event_type="recovered")
        sent = send_text_alert(
            alert,
            message=arlo_alert_message(result, event_type="recovered"),
            request_id=request_id,
        )
        sent["eventType"] = "recovered"
        sent["at"] = now_iso()
        status["lastSent"] = sent if sent.get("ok") else None
        status["lastError"] = None if sent.get("ok") else sent.get("error")
        if sent.get("ok"):
            alert_state["lastRecoverySentAt"] = status["lastSent"]["at"]
        return status

    if failure_count < safe_int(alert.get("failureThreshold"), 3):
        status["waitingForThreshold"] = True
        return status
    if not alert_state.get("active"):
        alert_state["activeSince"] = result.get("finishedAt") or now_iso()
    alert_state["active"] = True
    result["alertActiveSince"] = alert_state.get("activeSince")
    last_alert_ts = max(last_sent_ts, last_attempt_ts)
    if cooldown > 0 and last_alert_ts > 0 and now_ts - last_alert_ts < cooldown:
        status["suppressedByCooldown"] = True
        status["lastSentAt"] = alert_state.get("lastSentAt")
        status["lastAttemptAt"] = alert_state.get("lastAttemptAt")
        return status

    request_id = arlo_alert_request_id(result, event_type="failure")
    sent = send_text_alert(
        alert,
        message=arlo_alert_message(result, event_type="failure"),
        request_id=request_id,
    )
    sent["eventType"] = "failure"
    sent["at"] = now_iso()
    alert_state.update({
        "lastAttemptTs": now_ts,
        "lastAttemptAt": sent["at"],
        "lastRequestId": request_id,
    })
    if sent.get("ok"):
        alert_state.update({
            "lastSentTs": now_ts,
            "lastSentAt": sent["at"],
        })
        status["lastSent"] = sent
        status["lastError"] = None
    else:
        status["lastSent"] = None
        status["lastError"] = sent.get("error")
    return status


def unknown_serial_actions(result: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        action
        for action in result.get("actions", [])
        if (
            isinstance(action, dict)
            and action.get("action") == "skipped"
            and action.get("reason") == "unknown-camera-serial"
            and string_like(action.get("deviceId"))
        )
    ]


def maybe_send_unknown_serial_alert(
    *,
    config: dict[str, Any],
    result: dict[str, Any],
    state: dict[str, Any],
) -> dict[str, Any] | None:
    actions = unknown_serial_actions(result)
    if not actions:
        return None
    alert = arlo_alert_config(config)
    status: dict[str, Any] = {
        "enabled": bool(alert.get("enabled")),
        "serials": sorted({string_like(action.get("deviceId")).upper() for action in actions}),
        "recipientConfigured": bool(alert.get("recipient")),
        "clientConfigured": bool(alert.get("clientPath")),
    }
    if not alert.get("enabled"):
        return status
    if not alert.get("recipient") or not alert.get("clientPath"):
        status["lastError"] = "missing alert recipient or client path"
        return status

    now_ts = time.time()
    cooldown = safe_int(alert.get("cooldownSeconds"), 3600)
    alert_state = arlo_alert_state(state).setdefault("unknownSerials", {})
    if not isinstance(alert_state, dict):
        alert_state = {}
        arlo_alert_state(state)["unknownSerials"] = alert_state
    last_attempt_ts = float(alert_state.get("lastAttemptTs", 0) or 0)
    last_sent_ts = float(alert_state.get("lastSentTs", 0) or 0)
    last_alert_ts = max(last_attempt_ts, last_sent_ts)
    if cooldown > 0 and last_alert_ts > 0 and now_ts - last_alert_ts < cooldown:
        status["suppressedByCooldown"] = True
        status["lastSentAt"] = alert_state.get("lastSentAt")
        return status

    serials = status["serials"]
    examples = [
        f"{string_like(action.get('deviceId')).upper()} {string_like(action.get('filename'))}"
        for action in actions[:5]
    ]
    message = "\n".join(
        [
            "!!! ARLO LOCAL STORAGE ALERT !!!",
            "Arlo saw a camera serial that is not mapped, so those clips cannot enter the normal pipeline.",
            f"Serials: {', '.join(serials)}",
            "Fix: add the serial to config.json as review-only or name the camera.",
            *examples,
        ]
    )
    fingerprint = hashlib.sha256(
        "\n".join([
            "unknown-serial",
            string_like(result.get("hubId")),
            string_like(result.get("finishedAt")),
            *serials,
        ]).encode("utf-8")
    ).hexdigest()[:16]
    request_id = f"arlo-local-storage:unknown-serial:{fingerprint}"
    sent = send_text_alert(alert, message=message, request_id=request_id)
    sent["eventType"] = "unknown-serial"
    sent["at"] = now_iso()
    alert_state.update({
        "lastAttemptTs": now_ts,
        "lastAttemptAt": sent["at"],
        "lastRequestId": request_id,
        "lastSerials": serials,
    })
    if sent.get("ok"):
        alert_state["lastSentTs"] = now_ts
        alert_state["lastSentAt"] = sent["at"]
        status["lastSent"] = sent
        status["lastError"] = None
    else:
        status["lastSent"] = None
        status["lastError"] = sent.get("error")
    return status


def run_downloader(settings: dict[str, Any], *, timeout: int) -> dict[str, Any]:
    today = datetime.now().strftime("%Y%m%d")
    start_date = string_like(settings.get("startDate")) or today
    end_date = string_like(settings.get("endDate")) or today
    with tempfile.TemporaryDirectory(prefix="arlo-poller-") as temp_dir:
        temp_root = Path(temp_dir)
        command = [
            sys.executable,
            str(ROOT / "scripts" / "arlo_local_storage_download.py"),
            "--capture",
            str(settings["capture"]),
            "--client-pem",
            str(settings["clientPem"]),
            "--hub-id",
            string_like(settings["hubId"]),
            "--hub-host",
            string_like(settings["hubHost"]),
            "--hub-port",
            str(settings["hubPort"]),
            "--hub-xcloud-id",
            string_like(settings["hubXcloudId"]),
            "--start-date",
            start_date,
            "--end-date",
            end_date,
            "--out",
            str(settings["downloadRoot"]),
            "--download",
            "--timeout",
            str(timeout),
        ]
        if settings.get("cloudTemplateCapture"):
            command.extend(["--cloud-template-capture", str(settings["cloudTemplateCapture"])])
        if settings.get("skipCloudOpen"):
            command.append("--skip-cloud-open")
        known_devices = sorted({string_like(item).upper() for item in settings.get("knownDeviceIds", []) if string_like(item)})
        if known_devices:
            known_path = temp_root / "known-devices.json"
            known_path.write_text(json.dumps(known_devices), encoding="utf-8")
            command.extend(["--known-devices-json", str(known_path)])
        skip_known = sorted({string_like(item).upper() for item in settings.get("skipKnownClipKeys", []) if string_like(item)})
        if skip_known:
            skip_path = temp_root / "skip-known.json"
            skip_path.write_text(json.dumps(skip_known), encoding="utf-8")
            command.extend(["--skip-known-json", str(skip_path)])
        try:
            completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout + 150)
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "error": f"downloader timed out after {timeout + 150} seconds",
                "stdout": string_like(exc.stdout)[-1000:],
                "stderr": string_like(exc.stderr)[-1000:],
            }
    try:
        parsed = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "returnCode": completed.returncode,
            "error": f"downloader returned invalid JSON: {exc}",
            "stdout": completed.stdout[-1000:],
            "stderr": completed.stderr[-1000:],
        }
    if not isinstance(parsed, dict):
        return {"ok": False, "returnCode": completed.returncode, "error": "downloader result was not an object"}
    parsed["returnCode"] = completed.returncode
    if completed.stderr:
        parsed["stderrPreview"] = completed.stderr[-1000:]
    return parsed


def downloaded_status_counts(download_result: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    downloads = download_result.get("downloaded", [])
    if not isinstance(downloads, list):
        return counts
    for item in downloads:
        if not isinstance(item, dict):
            continue
        status = string_like(item.get("status")) or "unknown"
        counts[status] = counts.get(status, 0) + 1
    return counts


def downloader_result_has_rows(download_result: dict[str, Any]) -> bool:
    clips = download_result.get("clips")
    downloaded = download_result.get("downloaded")
    return (isinstance(clips, list) and bool(clips)) or (
        isinstance(downloaded, list) and bool(downloaded)
    )


def downloader_local_failure_reason(download_result: dict[str, Any]) -> str:
    local = download_result.get("local")
    if not isinstance(local, dict):
        return ""
    reasons: list[str] = []
    for key in ("metadata", "list"):
        status = local.get(key)
        if not isinstance(status, dict):
            continue
        if status.get("ok"):
            continue
        text = string_like(status.get("reason")) or string_like(status.get("errorPreview"))
        if text:
            reasons.append(text)
    return "; ".join(reasons)


def downloader_has_transient_local_failure(download_result: dict[str, Any]) -> bool:
    reason = downloader_local_failure_reason(download_result).lower()
    if not reason:
        return False
    transient_markers = (
        "connection refused",
        "timed out",
        "timeout",
        "temporary failure",
        "no route to host",
        "network is unreachable",
        "connection reset",
    )
    return any(marker in reason for marker in transient_markers)


def summarize_downloader_attempt(download_result: dict[str, Any]) -> dict[str, Any]:
    cloud_open = download_result.get("cloudOpen")
    cloud_open_ok = None
    if isinstance(cloud_open, list) and cloud_open:
        cloud_open_ok = all(isinstance(item, dict) and bool(item.get("ok")) for item in cloud_open)
    return {
        "ok": bool(download_result.get("ok")),
        "hasRows": downloader_result_has_rows(download_result),
        "cloudOpenOk": cloud_open_ok,
        "localFailureReason": downloader_local_failure_reason(download_result),
    }


def unique_destination_path(path: Path) -> Path:
    if not path.exists():
        return path
    for index in range(2, 1000):
        candidate = path.with_name(f"{path.stem}-{index}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"could not find unique destination for {path}")


def import_downloaded_clips(
    *,
    config: dict[str, Any],
    download_result: dict[str, Any],
    state: dict[str, Any],
    import_existing: bool,
) -> list[dict[str, Any]]:
    inbound_dir = Path(string_like(config.get("inbound_dir")) or ROOT / "inbound")
    imported = state.setdefault("imported", {})
    if not isinstance(imported, dict):
        imported = {}
        state["imported"] = imported

    clips = download_result.get("clips", [])
    downloads = download_result.get("downloaded", [])
    if not isinstance(clips, list) or not isinstance(downloads, list):
        return []

    actions: list[dict[str, Any]] = []
    for clip, downloaded in zip(clips, downloads):
        try:
            if not isinstance(clip, dict) or not isinstance(downloaded, dict):
                continue
            device_id = string_like(clip.get("deviceId")).upper()
            filename = string_like(clip.get("filename"))
            created_date = clip.get("createdDate")
            seen_key = arlo_clip_key(device_id, filename, created_date)
            seen_before = seen_key in state_mapping(state, "seenClips")
            metadata = camera_metadata(config, device_id)
            if metadata is None:
                was_unknown = device_id in state_mapping(state, "unknownSerials")
                remember_unknown_serial(state, device_id, filename)
                remember_seen_clip(
                    state,
                    device_id=device_id,
                    filename=filename,
                    created_date=created_date,
                    status="unknown-camera-serial",
                )
                if was_unknown or seen_before:
                    continue
                actions.append({
                    "action": "skipped",
                    "reason": "unknown-camera-serial",
                    "deviceId": device_id,
                    "filename": filename,
                })
                continue
            state_mapping(state, "unknownSerials").pop(device_id, None)
            status = string_like(downloaded.get("status"))
            if status == "skipped-known":
                continue
            if status != "downloaded" and not (import_existing and status == "skipped-existing"):
                if status == "skipped-existing":
                    remember_seen_clip(
                        state,
                        device_id=device_id,
                        filename=filename,
                        created_date=created_date,
                        status="skipped-existing",
                    )
                    if seen_before:
                        continue
                actions.append({
                    "action": "skipped",
                    "reason": status or "not-downloaded",
                    "deviceId": device_id,
                    "filename": filename,
                    "cameraSlug": metadata["slug"],
                })
                continue
            source_path = Path(string_like(downloaded.get("path")))
            if not source_path.is_file():
                actions.append({
                    "action": "skipped",
                    "reason": "downloaded-file-missing",
                    "deviceId": device_id,
                    "filename": filename,
                    "cameraSlug": metadata["slug"],
                })
                continue
            source_size = int(source_path.stat().st_size)
            import_key = f"{device_id}:{filename}:{source_size}"
            target = inbound_dir / metadata["relativeInbound"] / filename
            if import_key in imported:
                remember_seen_clip(
                    state,
                    device_id=device_id,
                    filename=filename,
                    created_date=created_date,
                    status="already-imported",
                )
                actions.append({
                    "action": "already-imported",
                    "deviceId": device_id,
                    "filename": filename,
                    "cameraSlug": metadata["slug"],
                    "destinationPath": imported[import_key].get("destinationPath"),
                })
                continue
            if target.exists():
                if target.stat().st_size == source_size:
                    imported[import_key] = {
                        "importedAt": now_iso(),
                        "sourcePath": str(source_path),
                        "destinationPath": str(target),
                        "cameraSlug": metadata["slug"],
                        "bytes": source_size,
                    }
                    remember_seen_clip(
                        state,
                        device_id=device_id,
                        filename=filename,
                        created_date=created_date,
                        status="registered-existing-destination",
                    )
                    actions.append({
                        "action": "registered-existing-destination",
                        "deviceId": device_id,
                        "filename": filename,
                        "cameraSlug": metadata["slug"],
                        "destinationPath": str(target),
                    })
                    continue
                target = unique_destination_path(target)

            target.parent.mkdir(parents=True, exist_ok=True)
            tmp_target = target.with_name(f".{target.name}.{os.getpid()}.part")
            try:
                shutil.copy2(source_path, tmp_target)
                clip_ts = arlo_filename_timestamp(filename)
                if clip_ts is not None:
                    os.utime(tmp_target, (clip_ts, clip_ts))
                tmp_target.replace(target)
            finally:
                tmp_target.unlink(missing_ok=True)
            imported[import_key] = {
                "importedAt": now_iso(),
                "sourcePath": str(source_path),
                "destinationPath": str(target),
                "cameraSlug": metadata["slug"],
                "bytes": source_size,
            }
            remember_seen_clip(
                state,
                device_id=device_id,
                filename=filename,
                created_date=created_date,
                status="copied-to-inbound",
            )
            actions.append({
                "action": "copied-to-inbound",
                "deviceId": device_id,
                "filename": filename,
                "cameraSlug": metadata["slug"],
                "destinationPath": str(target),
                "bytes": source_size,
            })
        except Exception as exc:
            actions.append({
                "action": "error",
                "reason": str(exc),
                "deviceId": string_like(clip.get("deviceId") if isinstance(clip, dict) else ""),
                "filename": string_like(clip.get("filename") if isinstance(clip, dict) else ""),
            })
    return actions


def poll_once(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, Any]]:
    started_at = now_iso()
    result: dict[str, Any] = {
        "type": "arlo-local-storage-poller",
        "startedAt": started_at,
        "finishedAt": None,
        "ok": False,
        "intervalSeconds": max(1, safe_int(args.interval_seconds, 10)),
        "hubId": args.hub_id,
        "hubHost": args.hub_host,
        "hubPort": args.hub_port,
        "downloadResult": None,
        "actions": [],
    }
    config: dict[str, Any] = {}
    state: dict[str, Any] = {"imported": {}}

    try:
        config = load_json(args.config, {})
        settings = downloader_config(config, args)
        state = load_json(args.state_path, {"imported": {}, "seenClips": {}, "unknownSerials": {}})
        known_device_ids = known_camera_serials(config)
        settings["skipKnownClipKeys"] = downloader_skip_known_clip_keys(
            state,
            known_device_ids,
            import_existing=bool(args.import_existing),
        )
        settings["knownDeviceIds"] = sorted(known_device_ids)
        start_date, end_date = poll_date_range(
            state,
            catchup_days=int(settings.get("catchupDays", 2) or 2),
        )
        settings["startDate"] = start_date
        settings["endDate"] = end_date
        result["dateRange"] = {"start": start_date, "end": end_date}
        previous_failure_count = safe_int(state.get("consecutiveFailureCount"), 0)
        if not settings.get("skipCloudOpen"):
            last_cloud_open_at = float(state.get("lastCloudOpenTs", 0) or 0)
            refresh_seconds = int(settings.get("cloudOpenRefreshSeconds", 300) or 0)
            if (
                refresh_seconds > 0
                and bool(state.get("lastCloudOpenOk"))
                and last_cloud_open_at > 0
                and time.time() - last_cloud_open_at < refresh_seconds
            ):
                if previous_failure_count > 0:
                    result["cloudOpenCacheBypassedAfterFailure"] = True
                else:
                    settings["skipCloudOpen"] = True
                    result["cloudOpenSkippedByCache"] = True
        result["intervalSeconds"] = settings["intervalSeconds"]
        result["hubId"] = settings["hubId"]
        result["hubHost"] = settings["hubHost"]
        result["hubPort"] = settings["hubPort"]
        if not settings["capture"].is_file():
            raise RuntimeError(f"missing capture path: {settings['capture']}")
        if not settings["clientPem"].is_file():
            raise RuntimeError(f"missing client PEM path: {settings['clientPem']}")
        if settings.get("cloudTemplateCapture") and not settings["cloudTemplateCapture"].is_file():
            raise RuntimeError(f"missing cloud template capture path: {settings['cloudTemplateCapture']}")
        if not settings["hubId"] or not settings["hubHost"] or not settings["hubPort"]:
            raise RuntimeError("hub id, host, and port are required")
        download_result = run_downloader(settings, timeout=args.timeout)
        if (
            settings.get("skipCloudOpen")
            and result.get("cloudOpenSkippedByCache")
            and not download_result.get("ok")
            and not downloader_result_has_rows(download_result)
            and downloader_has_transient_local_failure(download_result)
        ):
            settings["skipCloudOpen"] = False
            result["cloudOpenRetriedAfterCachedLocalError"] = True
            download_result = run_downloader(settings, timeout=args.timeout)
        recovery_attempts: list[dict[str, Any]] = []
        retry_count = int(settings.get("cloudOpenRetryCount", 1) or 0)
        retry_delay = int(settings.get("cloudOpenRetryDelaySeconds", 15) or 0)
        while (
            retry_count > 0
            and not settings.get("skipCloudOpen")
            and not download_result.get("ok")
            and not downloader_result_has_rows(download_result)
            and downloader_has_transient_local_failure(download_result)
        ):
            retry_count -= 1
            if retry_delay > 0:
                time.sleep(retry_delay)
            retry_result = run_downloader(settings, timeout=args.timeout)
            recovery_attempts.append(summarize_downloader_attempt(retry_result))
            download_result = retry_result
            if download_result.get("ok") or downloader_result_has_rows(download_result):
                result["cloudOpenRecoveredAfterRetry"] = True
                break
        if recovery_attempts:
            result["cloudOpenRecoveryAttempts"] = recovery_attempts
        if not settings.get("skipCloudOpen"):
            state["lastCloudOpenTs"] = time.time()
            state["lastCloudOpenAt"] = now_iso()
            state["lastCloudOpenOk"] = bool(download_result.get("ok") or downloader_result_has_rows(download_result))
        status_counts = downloaded_status_counts(download_result)
        result["downloadResult"] = {
            "ok": bool(download_result.get("ok")),
            "clipCount": len(download_result.get("clips", [])) if isinstance(download_result.get("clips"), list) else 0,
            "downloadedCount": status_counts.get("downloaded", 0),
            "statusCounts": status_counts,
        }
        if not download_result.get("ok") and not downloader_result_has_rows(download_result):
            result["downloadError"] = download_result
            return result, state
        if not download_result.get("ok"):
            result["partialDownloadError"] = download_result
        result["actions"] = import_downloaded_clips(
            config=config,
            download_result=download_result,
            state=state,
            import_existing=args.import_existing,
        )
        action_errors = [action for action in result["actions"] if isinstance(action, dict) and action.get("action") == "error"]
        if action_errors:
            result["actionErrorCount"] = len(action_errors)
        result["ok"] = not action_errors
        if result["ok"] and not download_result.get("ok"):
            result["ok"] = True
        return result, state
    except Exception as exc:
        result["error"] = str(exc)
        return result, state
    finally:
        result["finishedAt"] = now_iso()
        if result.get("ok"):
            state["consecutiveFailureCount"] = 0
            state["lastSuccessfulPollAt"] = result["finishedAt"]
            result["lastSuccessfulPollAt"] = state["lastSuccessfulPollAt"]
        else:
            state["consecutiveFailureCount"] = int(state.get("consecutiveFailureCount", 0) or 0) + 1
            state["lastFailureAt"] = result["finishedAt"]
            result["lastFailureAt"] = state["lastFailureAt"]
        result["consecutiveFailureCount"] = state.get("consecutiveFailureCount", 0)
        alert_status = maybe_send_arlo_alert(config=config, result=result, state=state)
        if alert_status is not None:
            result["alert"] = alert_status
        unknown_serial_alert_status = maybe_send_unknown_serial_alert(config=config, result=result, state=state)
        if unknown_serial_alert_status is not None:
            result["unknownSerialAlert"] = unknown_serial_alert_status
        safe_write_json_atomic(args.status_path, result)
        safe_append_jsonl(args.log_path, result)
        safe_write_json_atomic(args.state_path, state)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Poll Arlo VMB4540 local USB storage and export newly saved clips into an inbound folder."
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--capture", default="")
    parser.add_argument("--cloud-template-capture", default="")
    parser.add_argument("--client-pem", default="")
    parser.add_argument("--hub-id", default="")
    parser.add_argument("--hub-host", default="")
    parser.add_argument("--hub-port", type=int, default=0)
    parser.add_argument("--hub-xcloud-id", default="")
    parser.add_argument("--download-root", type=Path, default=None)
    parser.add_argument("--state-path", type=Path, default=DEFAULT_STATE_PATH)
    parser.add_argument("--status-path", type=Path, default=DEFAULT_STATUS_PATH)
    parser.add_argument("--log-path", type=Path, default=DEFAULT_LOG_PATH)
    parser.add_argument("--interval-seconds", type=int, default=0)
    parser.add_argument("--timeout", type=int, default=40)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--import-existing", action="store_true")
    parser.add_argument("--skip-cloud-open", action="store_true")
    args = parser.parse_args()

    if args.once:
        result, _state = poll_once(args)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result.get("ok") else 1

    while True:
        try:
            result, _state = poll_once(args)
            interval_seconds = max(1, safe_int(result.get("intervalSeconds") or args.interval_seconds, 10))
        except Exception as exc:
            result = {
                "type": "arlo-local-storage-poller",
                "startedAt": now_iso(),
                "finishedAt": now_iso(),
                "ok": False,
                "error": f"uncaught poller loop error: {exc}",
                "intervalSeconds": max(1, safe_int(args.interval_seconds, 10)),
            }
            safe_write_json_atomic(args.status_path, result)
            safe_append_jsonl(args.log_path, result)
            interval_seconds = max(1, safe_int(args.interval_seconds, 10))
        time.sleep(interval_seconds)


if __name__ == "__main__":
    sys.exit(main())
