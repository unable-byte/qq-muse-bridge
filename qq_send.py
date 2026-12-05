#!/usr/bin/env python3
"""QQ official bot sender CLI.

Usage:
  qq_send.py --type c2c --target <user_openid> --content "hello"
  qq_send.py --type c2c --target <user_openid> --content-file reply.md --format markdown --msg-id <id> --msg-seq 1
  qq_send.py --type group --target <group_openid> --content "hi" --msg-id <id>
  qq_send.py --type c2c --target <openid> --image /path/to.png [--content "caption"]

Passive reply: pass --msg-id (and --msg-seq 1..5) within ~5 minutes of the
inbound message. Without --msg-id the send is an active message and is
subject to platform quota / permission (may fail with 40034105).
Success is judged by the returned message id. Secrets are never printed.

Changes in this patch (see PATCH_NOTES.md):
- Media uploads are validated first: file must exist, be non-empty
  and be <= 50 MB, otherwise the script refuses honestly instead of
  reading a huge file into memory or failing mid-upload.
- On upload failure only the platform code/message is reported,
  never the raw response body.
"""
from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qq_common import api_post  # noqa: E402

FILE_TYPE = {"image": 1, "video": 2, "voice": 3, "file": 4}
# Safety cap for one upload (base64 in memory). Above this, refuse
# honestly instead of OOMing; normal images/files are far smaller.
# This is a safety cap, not a verified platform limit.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024


def _target_path(kind: str, target: str, suffix: str) -> str:
    if kind == "c2c":
        return f"/v2/users/{target}/{suffix}"
    return f"/v2/groups/{target}/{suffix}"


def upload_media(kind: str, target: str, media_kind: str, path: Path) -> str:
    if not path.is_file():
        raise RuntimeError(f"media file not found: {path.name}")
    size = path.stat().st_size
    if size <= 0:
        raise RuntimeError(f"media file is empty: {path.name}")
    if size > MAX_UPLOAD_BYTES:
        raise RuntimeError(f"media file too large: {size} bytes > {MAX_UPLOAD_BYTES}")
    data_b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    body = {"file_type": FILE_TYPE[media_kind], "file_data": data_b64, "srv_send_msg": False}
    resp = api_post(_target_path(kind, target, "files"), body)
    file_info = resp.get("file_info", "")
    if not file_info:
        # Only the platform code/message, never the raw body.
        raise RuntimeError(
            "media upload failed: "
            f"code={resp.get('code')} message={resp.get('message')}")
    return file_info


def main() -> int:
    p = argparse.ArgumentParser(description="Send a QQ official-bot message")
    p.add_argument("--type", choices=["c2c", "group"], required=True)
    p.add_argument("--target", required=True, help="user_openid (c2c) or group_openid (group)")
    p.add_argument("--content", default="")
    p.add_argument("--content-file", default="")
    p.add_argument("--format", choices=["text", "markdown"], default="text")
    p.add_argument("--msg-id", default="", help="inbound message id for passive reply")
    p.add_argument("--msg-seq", type=int, default=1)
    p.add_argument("--image", default="")
    p.add_argument("--video", default="")
    p.add_argument("--voice", default="", help="silk format only; transcode mp3/wav first")
    p.add_argument("--file", default="")
    args = p.parse_args()

    content = args.content
    if args.content_file:
        content = Path(args.content_file).read_text(encoding="utf-8")

    media_kind = ""
    media_path = ""
    for k in ("image", "video", "voice", "file"):
        v = getattr(args, k)
        if v:
            media_kind, media_path = k, v
            break

    body: dict = {}
    if media_kind:
        file_info = upload_media(args.type, args.target, media_kind, Path(media_path))
        body = {"msg_type": 7, "media": {"file_info": file_info}}
        if content:
            body["content"] = content
    elif args.format == "markdown":
        body = {"msg_type": 2, "markdown": {"content": content}}
    else:
        body = {"msg_type": 0, "content": content}

    if args.msg_id:
        body["msg_id"] = args.msg_id
        body["msg_seq"] = args.msg_seq

    resp = api_post(_target_path(args.type, args.target, "messages"), body)
    msg_id = resp.get("id", "")
    if not msg_id:
        print(json.dumps({"ok": False, "response": resp}, ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, "id": msg_id, "timestamp": resp.get("timestamp", "")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
