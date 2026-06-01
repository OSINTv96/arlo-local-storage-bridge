# Capture File Notes

This bridge needs private Arlo request data from your own logged-in session.

The capture file is JSONL. Each line should have:

```json
{
  "payload": {
    "url": "https://myapi.arlo.com/...",
    "headers": {},
    "body": ""
  }
}
```

The downloader looks for:

- A RATLS token request: `/ratls/token/`
- Cloud notify requests: `/devices/notify/`
- Optional local list request: `/hmsls/list/`

The bridge reuses the shape of those captured requests, then swaps in your current hub ID and token.

Never share your real capture file. It can contain account auth headers.

