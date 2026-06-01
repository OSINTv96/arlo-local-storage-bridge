#!/usr/bin/env python3

from __future__ import annotations

import argparse
import base64
import json
from types import SimpleNamespace
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_STATE_OUT = ROOT / "state" / "arlo-local-storage-downloads"


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in path.read_text(errors="ignore").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def load_json_string_set(path: Path | None) -> set[str]:
    if path is None:
        return set()
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    if isinstance(parsed, list):
        return {str(item).strip().upper() for item in parsed if str(item).strip()}
    if isinstance(parsed, dict):
        values = parsed.get("items", parsed.get("keys", parsed))
        if isinstance(values, list):
            return {str(item).strip().upper() for item in values if str(item).strip()}
        return {str(key).strip().upper() for key in parsed if str(key).strip()}
    return set()


def clip_key(device_id: str, filename: str, created_date: Any = None) -> str:
    return f"{str(device_id).strip().upper()}:{str(filename).strip()}:{str(created_date or '').strip()}".upper()


def payloads(path: Path) -> list[dict[str, Any]]:
    return [
        row.get("payload") or {}
        for row in load_jsonl(path)
        if isinstance(row.get("payload"), dict)
    ]


def latest_payload(
    capture_path: Path,
    predicate: Callable[[dict[str, Any]], bool],
    description: str,
) -> dict[str, Any]:
    matches = [payload for payload in payloads(capture_path) if predicate(payload)]
    if not matches:
        raise RuntimeError(f"missing captured Arlo request template for {description}")
    return matches[-1]


def decoded_body_object(payload: dict[str, Any]) -> dict[str, Any]:
    body = payload.get("body")
    raw: bytes | None = None
    if isinstance(body, dict) and isinstance(body.get("base64"), str):
        raw = base64.b64decode(body["base64"])
    elif isinstance(body, str):
        raw = body.encode("utf-8")
    if not raw:
        raise RuntimeError("captured request template has no JSON body")
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise RuntimeError("captured request body is not a JSON object")
    return parsed


def clean_headers(headers: dict[str, Any] | None, body_len: int | None = None) -> dict[str, str]:
    cleaned = {
        str(key): str(value)
        for key, value in dict(headers or {}).items()
        if value is not None
    }
    for key in list(cleaned):
        if key.lower() in {"host", "content-length", "accept-encoding"}:
            cleaned.pop(key, None)
    if body_len is not None:
        cleaned["Content-Length"] = str(body_len)
    return cleaned


def request_bytes(
    method: str,
    url: str,
    headers: dict[str, str],
    *,
    body: bytes | None = None,
    ctx: ssl.SSLContext | None = None,
    timeout: int = 40,
) -> tuple[int, str, dict[str, str], bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, context=ctx, timeout=timeout) as response:
            return response.status, response.reason, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.reason, dict(exc.headers), exc.read()
    except urllib.error.URLError as exc:
        return 0, str(exc.reason), {}, b""
    except Exception as exc:
        return 0, f"{exc.__class__.__name__}: {exc}", {}, b""


def request_stream_to_file(
    method: str,
    url: str,
    headers: dict[str, str],
    target: Path,
    *,
    body: bytes | None = None,
    ctx: ssl.SSLContext | None = None,
    timeout: int = 40,
    chunk_size: int = 1024 * 1024,
) -> tuple[int, str, dict[str, str], int, bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, context=ctx, timeout=timeout) as response:
            bytes_written = 0
            with target.open("wb") as handle:
                while True:
                    chunk = response.read(chunk_size)
                    if not chunk:
                        break
                    handle.write(chunk)
                    bytes_written += len(chunk)
            return response.status, response.reason, dict(response.headers), bytes_written, b""
    except urllib.error.HTTPError as exc:
        return exc.code, exc.reason, dict(exc.headers), 0, exc.read(512)
    except urllib.error.URLError as exc:
        return 0, str(exc.reason), {}, 0, b""
    except Exception as exc:
        return 0, f"{exc.__class__.__name__}: {exc}", {}, 0, b""


def json_body(body: bytes) -> dict[str, Any]:
    parsed = json.loads(body.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise RuntimeError("response body is not a JSON object")
    return parsed


def discover_hub(instance: str, timeout_seconds: float = 3.0) -> dict[str, Any]:
    try:
        process = subprocess.Popen(
            ["dns-sd", "-L", instance, "_arlo-ls._tcp", "local"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
    except FileNotFoundError:
        return {"host": "", "port": None, "hubId": ""}
    try:
        try:
            output, _ = process.communicate(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            process.kill()
            output, _ = process.communicate()
    finally:
        if process.poll() is None:
            process.kill()

    host = ""
    port: int | None = None
    hub_id = ""
    for line in output.splitlines():
        reached = re.search(r"can be reached at ([^ ]+):(\d+)", line)
        if reached:
            host = reached.group(1).rstrip(".")
            port = int(reached.group(2))
        if "deviceid=" in line:
            hub_id = line.split("deviceid=", 1)[1].strip().split()[0]
    return {"host": host, "port": port, "hubId": hub_id}


def resolve_hub_endpoint(args: argparse.Namespace | SimpleNamespace, discovered: dict[str, Any]) -> dict[str, Any]:
    discovered_hub_id = str(discovered.get("hubId") or "").strip()
    discovered_host = str(discovered.get("host") or "").strip()
    discovered_port = int(discovered.get("port") or 0)
    configured_hub_id = str(args.hub_id or "").strip()
    discovered_matches = bool(
        discovered_host
        and discovered_port
        and discovered_hub_id
        and (not configured_hub_id or discovered_hub_id == configured_hub_id)
    )
    return {
        "id": configured_hub_id or discovered_hub_id,
        "host": discovered_host if discovered_matches else str(args.hub_host or discovered_host or "").strip(),
        "port": discovered_port if discovered_matches else int(args.hub_port or discovered_port or 0),
        "usingDiscoveredEndpoint": discovered_matches,
    }


def notify_template_matches(payload: dict[str, Any], action: str, resource: str) -> bool:
    if "/devices/notify/" not in str(payload.get("url") or ""):
        return False
    try:
        body = decoded_body_object(payload)
    except Exception:
        return False
    return body.get("action") == action and body.get("resource") == resource


def cloud_notify(
    capture_path: Path,
    *,
    hub_id: str,
    action: str,
    resource: str,
    timeout: int,
    template_capture_path: Path | None = None,
    hub_xcloud_id: str = "",
) -> dict[str, Any]:
    body_capture_path = template_capture_path or capture_path
    template = latest_payload(
        body_capture_path,
        lambda payload: notify_template_matches(payload, action, resource),
        f"cloud notify {resource} {action}",
    )
    body = decoded_body_object(template)
    body["to"] = hub_id
    body["transId"] = f"public-bridge!arlo-local!{int(time.time() * 1000)}"
    raw_body = json.dumps(body, separators=(",", ":")).encode("utf-8")
    headers = clean_headers(template.get("headers"), len(raw_body))
    if body_capture_path != capture_path:
        try:
            header_template = latest_payload(
                capture_path,
                lambda payload: "myapi.arlo.com" in str(payload.get("url") or ""),
                "current Arlo cloud auth headers",
            )
            current_headers = clean_headers(header_template.get("headers"))
            for key in ("Authorization", "Auth-Version", "Accept", "Accept-Language", "Content-Type", "User-Agent"):
                if current_headers.get(key):
                    headers[key] = current_headers[key]
        except RuntimeError:
            pass
    if hub_xcloud_id:
        headers["xcloudId"] = hub_xcloud_id
    headers["x-transaction-id"] = body["transId"]
    status, reason, _headers, response_body = request_bytes(
        "POST",
        f"https://myapi.arlo.com/hmsweb/users/devices/notify/{hub_id}",
        headers,
        body=raw_body,
        timeout=timeout,
    )
    return {
        "resource": resource,
        "action": action,
        "status": status,
        "reason": reason,
        "ok": 200 <= status < 300,
        "errorPreview": response_body[:200].decode("utf-8", "replace") if status >= 400 else "",
    }


def fetch_ratls_token(capture_path: Path, *, hub_id: str, timeout: int) -> str:
    template = latest_payload(
        capture_path,
        lambda payload: "/ratls/token/" in str(payload.get("url") or ""),
        "RATLS token",
    )
    headers = clean_headers(template.get("headers"))
    status, reason, _headers, body = request_bytes(
        "GET",
        f"https://myapi.arlo.com/hmsweb/users/device/ratls/token/{hub_id}",
        headers,
        timeout=timeout,
    )
    if status != 200:
        preview = body[:300].decode("utf-8", "replace")
        raise RuntimeError(f"RATLS token failed: {status} {reason}: {preview}")
    token = (json_body(body).get("data") or {}).get("ratlsToken")
    if not isinstance(token, str) or not token:
        raise RuntimeError("RATLS token response did not contain data.ratlsToken")
    return token


def local_headers(capture_path: Path, token: str) -> dict[str, str]:
    try:
        template = latest_payload(
            capture_path,
            lambda payload: "/hmsls/list/" in str(payload.get("url") or ""),
            "local hmsls list",
        )
        headers = clean_headers(template.get("headers"))
    except RuntimeError:
        template = latest_payload(
            capture_path,
            lambda payload: "/ratls/token/" in str(payload.get("url") or ""),
            "RATLS token fallback headers",
        )
        headers = {
            key: value
            for key, value in clean_headers(template.get("headers")).items()
            if key.lower() in {"accept", "accept-language", "auth-version", "content-type", "user-agent"}
        }
    headers["Authorization"] = f"Bearer {token}"
    return headers


def local_json(
    *,
    base_url: str,
    path: str,
    headers: dict[str, str],
    ctx: ssl.SSLContext,
    timeout: int,
) -> tuple[int, str, dict[str, Any] | None, str]:
    status, reason, _headers, body = request_bytes(
        "GET",
        f"{base_url}{path}",
        headers,
        ctx=ctx,
        timeout=timeout,
    )
    if status != 200:
        return status, reason, None, body[:300].decode("utf-8", "replace")
    return status, reason, json_body(body), ""


def is_transient_local_error(status: int, reason: str) -> bool:
    if status != 0:
        return False
    normalized = str(reason or "").lower()
    transient_markers = (
        "connection refused",
        "timed out",
        "timeout",
        "nodename nor servname",
        "temporary failure",
        "no route to host",
        "network is unreachable",
        "connection reset",
        "_ssl.c",
    )
    return any(marker in normalized for marker in transient_markers)


def local_json_with_retries(
    *,
    base_url: str,
    path: str,
    headers: dict[str, str],
    ctx: ssl.SSLContext,
    timeout: int,
    attempts: int,
    delay_seconds: float,
) -> tuple[int, str, dict[str, Any] | None, str, list[dict[str, Any]]]:
    history: list[dict[str, Any]] = []
    max_attempts = max(1, attempts)
    for attempt in range(1, max_attempts + 1):
        status, reason, payload, error = local_json(
            base_url=base_url,
            path=path,
            headers=headers,
            ctx=ctx,
            timeout=timeout,
        )
        history.append({
            "attempt": attempt,
            "status": status,
            "reason": reason,
            "ok": status == 200,
        })
        if status == 200 or not is_transient_local_error(status, reason) or attempt == max_attempts:
            return status, reason, payload, error, history
        time.sleep(max(0.0, delay_seconds))
    return status, reason, payload, error, history


def download_clip(
    *,
    base_url: str,
    rel_url: str,
    target: Path,
    headers: dict[str, str],
    ctx: ssl.SSLContext,
    timeout: int,
    overwrite: bool,
) -> dict[str, Any]:
    tmp_target = target.with_suffix(target.suffix + ".part")
    try:
        if target.exists() and not overwrite:
            return {"path": str(target), "status": "skipped-existing", "bytes": target.stat().st_size}
        target.parent.mkdir(parents=True, exist_ok=True)
        video_headers = dict(headers)
        video_headers["Accept"] = "video/mp4,*/*"
        status, reason, response_headers, bytes_written, error_preview = request_stream_to_file(
            "GET",
            f"{base_url}/hmsls/playback/{rel_url.lstrip('/')}",
            video_headers,
            tmp_target,
            ctx=ctx,
            timeout=timeout,
        )
        if status != 200:
            return {
                "path": str(target),
                "status": "failed",
                "httpStatus": status,
                "reason": reason,
                "errorPreview": error_preview[:200].decode("utf-8", "replace"),
            }
        tmp_target.replace(target)
        return {
            "path": str(target),
            "status": "downloaded",
            "bytes": bytes_written,
            "contentLength": response_headers.get("Content-Length"),
        }
    except Exception as exc:
        return {
            "path": str(target),
            "status": "failed",
            "reason": f"{exc.__class__.__name__}: {exc}",
        }
    finally:
        tmp_target.unlink(missing_ok=True)


def main() -> int:
    today = datetime.now().strftime("%Y%m%d")
    parser = argparse.ArgumentParser(
        description="List or download Arlo VMB4540 local USB clips through the hub local-storage API."
    )
    parser.add_argument("--capture", required=True, type=Path, help="Private Arlo app capture JSONL with cloud auth headers.")
    parser.add_argument("--client-pem", required=True, type=Path, help="Private RATLS client certificate PEM.")
    parser.add_argument("--cloud-template-capture", type=Path, default=None, help="Optional older capture with devices/notify request bodies.")
    parser.add_argument("--hub-id", default="", help="VMB4540 hub id; defaults from mDNS TXT deviceid.")
    parser.add_argument("--hub-host", default="", help="VMB4540 host or IP; defaults from mDNS.")
    parser.add_argument("--hub-port", type=int, default=0, help="VMB4540 local-storage port; defaults from mDNS.")
    parser.add_argument("--hub-xcloud-id", default="", help="Arlo xCloud id for the target hub, used for cloud notify wake calls.")
    parser.add_argument("--hub-instance", default="VMB4540", help="mDNS instance name for _arlo-ls._tcp.")
    parser.add_argument("--start-date", default=today, help="YYYYMMDD start date.")
    parser.add_argument("--end-date", default=today, help="YYYYMMDD end date.")
    parser.add_argument("--out", type=Path, default=DEFAULT_STATE_OUT, help="Output root; downloads go under OUT/Arlo/<deviceId>/")
    parser.add_argument("--download", action="store_true", help="Download listed clips; without this, only list clips.")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite already downloaded files.")
    parser.add_argument("--skip-cloud-open", action="store_true", help="Skip cloud storage/ratls open calls.")
    parser.add_argument("--skip-known-json", type=Path, default=None, help="JSON list of clip keys already handled by the poller.")
    parser.add_argument("--known-devices-json", type=Path, default=None, help="JSON list of configured camera serials to download.")
    parser.add_argument("--local-retry-attempts", type=int, default=4, help="Retry transient hub-local API failures before declaring the poll failed.")
    parser.add_argument("--local-retry-delay-seconds", type=float, default=3.0, help="Delay between transient hub-local API retries.")
    parser.add_argument("--post-cloud-open-delay-seconds", type=float, default=2.0, help="Wait after cloud open so the hub-local API can start listening.")
    parser.add_argument("--timeout", type=int, default=40)
    args = parser.parse_args()

    if not args.capture.exists():
        raise SystemExit(f"missing capture: {args.capture}")
    if not args.client_pem.exists():
        raise SystemExit(f"missing client PEM: {args.client_pem}")
    if args.cloud_template_capture is not None and not args.cloud_template_capture.exists():
        raise SystemExit(f"missing cloud template capture: {args.cloud_template_capture}")

    skip_known = load_json_string_set(args.skip_known_json)
    known_devices = load_json_string_set(args.known_devices_json)

    discovered = discover_hub(args.hub_instance)
    hub_endpoint = resolve_hub_endpoint(args, discovered)
    hub_id = hub_endpoint["id"]
    hub_host = hub_endpoint["host"]
    hub_port = hub_endpoint["port"]
    if not hub_id or not hub_host or not hub_port:
        raise SystemExit("could not resolve hub id, host, and port; pass --hub-id, --hub-host, and --hub-port")

    result: dict[str, Any] = {
        "type": "arlo-local-storage-download",
        "hub": {
            "id": hub_id,
            "host": hub_host,
            "port": hub_port,
            "discovered": discovered,
            "usingDiscoveredEndpoint": hub_endpoint["usingDiscoveredEndpoint"],
        },
        "dateRange": {"start": args.start_date, "end": args.end_date},
        "download": bool(args.download),
        "out": str(args.out),
        "cloudOpen": [],
        "local": {},
        "clips": [],
        "downloaded": [],
        "ok": False,
    }

    if not args.skip_cloud_open:
        for resource, action in (("storage", "get"), ("storage/ratls", "get"), ("storage/ratls", "open")):
            try:
                result["cloudOpen"].append(
                    cloud_notify(
                        args.capture,
                        hub_id=hub_id,
                        action=action,
                        resource=resource,
                        timeout=args.timeout,
                        template_capture_path=args.cloud_template_capture,
                        hub_xcloud_id=args.hub_xcloud_id,
                    )
                )
            except RuntimeError as exc:
                if "missing captured Arlo request template" not in str(exc):
                    raise
                result["cloudOpen"].append(
                    {
                        "resource": resource,
                        "action": action,
                        "status": "skipped",
                        "reason": str(exc),
                        "ok": False,
                    }
                )

    if result["cloudOpen"] and args.post_cloud_open_delay_seconds > 0:
        time.sleep(args.post_cloud_open_delay_seconds)

    token = fetch_ratls_token(args.capture, hub_id=hub_id, timeout=args.timeout)
    headers = local_headers(args.capture, token)
    ctx = ssl._create_unverified_context()
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
    except ssl.SSLError:
        pass
    ctx.load_cert_chain(str(args.client_pem))
    base_url = f"https://{hub_host}:{hub_port}"

    metadata_status, metadata_reason, metadata_payload, metadata_error, metadata_attempts = local_json_with_retries(
        base_url=base_url,
        path=f"/hmsls/metadata/{args.start_date}/{args.end_date}",
        headers=headers,
        ctx=ctx,
        timeout=args.timeout,
        attempts=args.local_retry_attempts,
        delay_seconds=args.local_retry_delay_seconds,
    )
    result["local"]["metadata"] = {
        "status": metadata_status,
        "reason": metadata_reason,
        "ok": metadata_status == 200,
        "errorPreview": metadata_error,
        "attempts": len(metadata_attempts),
    }
    if len(metadata_attempts) > 1:
        result["local"]["metadata"]["retryReasons"] = [
            str(item.get("reason") or "") for item in metadata_attempts[:-1]
        ]
    if metadata_payload is not None:
        result["local"]["metadata"]["success"] = metadata_payload.get("success")

    list_status, list_reason, list_payload, list_error, list_attempts = local_json_with_retries(
        base_url=base_url,
        path=f"/hmsls/list/{args.start_date}/{args.end_date}",
        headers=headers,
        ctx=ctx,
        timeout=args.timeout,
        attempts=args.local_retry_attempts,
        delay_seconds=args.local_retry_delay_seconds,
    )
    result["local"]["list"] = {
        "status": list_status,
        "reason": list_reason,
        "ok": list_status == 200,
        "errorPreview": list_error,
        "attempts": len(list_attempts),
    }
    if len(list_attempts) > 1:
        result["local"]["list"]["retryReasons"] = [
            str(item.get("reason") or "") for item in list_attempts[:-1]
        ]
    if list_payload is None:
        print(json.dumps(result, indent=2, sort_keys=True))
        return 1

    clips = list_payload.get("data") or []
    if not isinstance(clips, list):
        raise SystemExit("local list response data was not an array")
    for index, clip in enumerate(clips):
        if not isinstance(clip, dict):
            continue
        rel_url = clip.get("presignedContentUrl")
        if not isinstance(rel_url, str) or not rel_url:
            continue
        filename = PurePosixPath(rel_url).name or f"clip-{index}.mp4"
        device_id = str(clip.get("deviceId") or "unknown-device").strip().upper()
        target = args.out / "Arlo" / device_id / filename
        summary = {
            "index": index,
            "deviceId": device_id,
            "createdDate": clip.get("createdDate"),
            "filename": filename,
            "presignedContentUrl": rel_url,
        }
        result["clips"].append(summary)
        if args.download:
            key = clip_key(device_id, filename, clip.get("createdDate"))
            if key in skip_known and not args.overwrite:
                result["downloaded"].append(
                    {
                        "path": str(target),
                        "status": "skipped-known",
                        "reason": "already-handled-by-poller",
                    }
                )
                continue
            if known_devices and device_id not in known_devices:
                result["downloaded"].append(
                    {
                        "path": str(target),
                        "status": "skipped-unknown-serial",
                        "reason": "unknown-camera-serial",
                    }
                )
                continue
            try:
                result["downloaded"].append(
                    download_clip(
                        base_url=base_url,
                        rel_url=rel_url,
                        target=target,
                        headers=headers,
                        ctx=ctx,
                        timeout=max(args.timeout, 120),
                        overwrite=args.overwrite,
                    )
                )
            except Exception as exc:
                result["downloaded"].append(
                    {
                        "path": str(target),
                        "status": "failed",
                        "reason": f"{exc.__class__.__name__}: {exc}",
                    }
                )

    result["local"]["list"]["success"] = list_payload.get("success")
    result["local"]["list"]["clipCount"] = len(result["clips"])
    result["ok"] = True
    if args.download:
        status_counts: dict[str, int] = {}
        for item in result["downloaded"]:
            status = str(item.get("status") or "unknown")
            status_counts[status] = status_counts.get(status, 0) + 1
        result["downloadStatusCounts"] = status_counts
        result["ok"] = all(
            item.get("status") in {
                "downloaded",
                "skipped-existing",
                "skipped-known",
                "skipped-unknown-serial",
            }
            for item in result["downloaded"]
        )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
