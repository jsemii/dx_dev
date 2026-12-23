#!/usr/bin/env python3
"""Send loopback control commands to the running local sensor gateway."""

from __future__ import annotations

import argparse
import json
import os
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def _request(base_url: str, token: str, path: str, payload: dict | None = None) -> dict:
    url = f"{base_url.rstrip('/')}{path}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = Request(
        url,
        data=data,
        method="GET" if payload is None else "POST",
        headers={"Content-Type": "application/json", "X-Internal-Token": token},
    )
    try:
        with urlopen(request, timeout=4) as response:
            return json.loads(response.read())
    except HTTPError as error:
        try:
            detail = json.loads(error.read()).get("error", "request_failed")
        except (json.JSONDecodeError, AttributeError):
            detail = "request_failed"
        raise SystemExit(f"gateway request failed ({error.code}): {detail}") from None
    except (URLError, TimeoutError):
        raise SystemExit("gateway is not reachable") from None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default=os.getenv("SENSOR_GATEWAY_BASE_URL", "http://127.0.0.1:8012"),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    observe = subparsers.add_parser("observe")
    observe.add_argument("--observe-seconds", type=float)
    observe.add_argument("--warmup-seconds", type=float)
    observe.add_argument("--no-movement-ratio", type=float)
    observe.add_argument(
        "--csi-only",
        action="store_true",
        help="measure CSI without requiring a door OPEN or creating care data",
    )
    ack = subparsers.add_parser("ack")
    ack.add_argument("--care-event-id", required=True)
    subparsers.add_parser("status")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    token = os.getenv("SENSOR_GATEWAY_CONTROL_TOKEN") or os.getenv(
        "SENSOR_INGEST_INTERNAL_TOKEN", ""
    )
    if len(token) < 32:
        raise SystemExit("set SENSOR_GATEWAY_CONTROL_TOKEN (at least 32 characters)")
    if args.command == "status":
        result = _request(args.base_url, token, "/status")
    elif args.command == "ack":
        result = _request(
            args.base_url,
            token,
            "/guidance-ack",
            {"care_event_id": args.care_event_id},
        )
    else:
        payload = {
            key: value
            for key, value in {
                "observe_seconds": args.observe_seconds,
                "warmup_seconds": args.warmup_seconds,
                "no_movement_ratio": args.no_movement_ratio,
                "mode": "CSI_ONLY" if args.csi_only else "CARE",
            }.items()
            if value is not None
        }
        result = _request(args.base_url, token, "/observe", payload)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
