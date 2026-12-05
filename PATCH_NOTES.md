# 补丁说明（中文）

本次更新直接推送到 main 分支，来源是同架构部署（`~/workspace/qq-bridge/`，机器人 jjmuse，2026-12-05 已处理 12 条消息，文字/图片/文件发送与图片接收均已实测通过）中验证过的修复。

## 改了什么

- **网关 `qq_gateway.py`**：断线重连先尝试 Resume（op 6），失败再重新 Identify（op 2）；启动时写 `data/gateway.pid`；收件箱记录不再保存 QQ CDN 下载链接，只保留文件名、类型、大小和本地路径；图片类型按文件名回退，不再记成通用的 `file`；下载超过 50 MB 直接中断并清理临时文件。
- **回复 `qq_reply.py`**：整条发送过程持有发送锁，两个 worker 同时处理同一条消息时只会发一次，另一个直接返回 `already_sending`；序号已被占用（40054005）视为已发送，5 分钟回复窗口过期（40034005）视为过期，不再无限重试；群聊回复覆盖所有 `GROUP_*` 事件。
- **发送 `qq_send.py`**：上传图片/文件前先校验文件存在、非空、不超过 50 MB；上传失败只返回平台的错误码和错误信息，不输出原始响应。
- **通用 `qq_common.py`**：确认序号的有效期从 24 小时改为 300 秒，过期后不再强制用序号 2。
- **巡检 `qq_patrol.sh`**：先查网关进程是否活着（PID 文件，再用 pgrep），不再只看 systemd 状态；活着的 nohup 网关不再被误判为挂掉，也不会再重复启动第二个网关。
- **新增 `qq_restart.sh`**：只按 `data/gateway.pid` 里的 PID 停网关，绝不用 `pkill -f`；支持 `--dry-run`，只看不改。
- **说明 `README.md`**：新增“本次更新”和“实测状态”，写明重启要用 `./qq_restart.sh`、不能同时跑 systemd 和 nohup、主动消息月度额度未验证。

## 没改什么

- `qq_claim.py`、`qq_bind.py`、`qq_health.py`、hooks、systemd、requirements、LICENSE 都没动。
- 没带 Muse 专用的 `qq_notify.py`、`qq_respond.py`，也没带任何 `.env`、owner、token、AppID/AppSecret。
- 没加“收到，正在回…”这种自动确认回复。

## 推送后还需要在真机上验证

1. 用 `./qq_restart.sh` 重启网关，确认 READY 且 `data/gateway.pid` 存在。
2. 杀掉网关再跑 `./qq_patrol.sh`，确认能重启且不会起第二个网关。
3. 断网重连，确认先走 Resume，失败再走全新 Identify。
4. 两个 worker 同时抢同一条消息，确认只发一次。
5. 从 QQ 发图片/文件，确认收件箱记录里没有下载链接、类型正确。
6. 消息超过 5 分钟再回复，确认返回过期并推进水位，不再重试。

---

# Patch notes — direct push to main (staging, NOT pushed yet)

Source: https://github.com/unable-byte/qq-muse-bridge
Staging directory: `~/workspace/qq-muse-bridge-pr/`
Prepared: 2026-12-05, from fixes proved live in a same-architecture
deployment (`~/workspace/qq-bridge/`, bot jjmuse, 12 messages processed,
image/file send and image receive verified — see README "实测状态").

**Nothing in this directory was pushed. No GitHub credentials were
used, no login happened, and the original repo at
`~/workspace/qq-muse-bridge/` was not edited in place.** The files
here are improved versions to be copied over the repo files of the
same name (plus the new `qq_restart.sh`), reviewed, then pushed by
the repo owner.

Suggested commit message for the direct push to main:

```
Fix send race, Resume, patrol/restart, ack seq and attachment URL handling

- Gateway: Resume (op 6) first on reconnect, fresh Identify fallback
- Reply: hold the send lock for the whole send; 40054005 = already
  sent, 40034005 = window expired (advance watermark, no retry loop)
- Ack seq only valid within the 300s passive window
- Patrol: check the live gateway process (PID/pgrep) before systemd;
  never start a second gateway while a nohup one is alive
- Add qq_restart.sh (PID-file only, never pkill -f); gateway writes
  data/gateway.pid on startup
- Attachments: never store the QQ CDN URL in inbox.jsonl; mime
  falls back to filename; media uploads validated (<=50 MB)
- README: verified test status, restart/patrol guidance
```

## Files in this staging directory

Only files that changed are included. Unchanged files
(`qq_claim.py`, `qq_bind.py`, `qq_health.py`, `hooks/`, `systemd/`,
`requirements.txt`, `LICENSE`, `.env.example`, `.gitignore`) are
NOT in staging and must NOT be overwritten.

### qq_common.py — changed
- `ACK_TTL_SECS = 300` (was an implicit 24h prune in `record_ack`).
- `record_ack()` now prunes ack entries older than 300s.
- `next_seq_for()` now returns 2 only if the ack entry is <300s old;
  older entries return 1.
- Why: passive replies only live ~5 minutes. A stale ack entry used
  to force seq 2 on a later, unrelated retry, which the platform
  rejects. Verified in our deployment: 4 old ack records that used
  to parse as seq 2 now parse as seq 1.

### qq_gateway.py — changed
- `run_session()` now takes `(session_id, last_seq)` and returns them.
  On reconnect it sends Resume (op 6, token + session_id + seq)
  first when a session_id exists; on op 9 (invalid session) it
  clears `session_id` so the next attempt does a fresh Identify
  (op 2). `main()` keeps session_id/last_seq across reconnects.
  The original code always did a fresh Identify and noted Resume
  "can be added once live-tested".
- `main()` writes `data/gateway.pid` (own PID) on startup, so
  `qq_restart.sh` / `qq_patrol.sh` can find it safely.
- `handle_event()` attachment handling: the download URL is popped
  from the record and never stored — only `url_present`,
  `filename`, `mime`, `size`, `local_path`, `download_route`,
  `download_attempts` (and `download_error` on failure) are kept.
  The original kept the full URL in the inbox record; QQ CDN URLs
  carry temporary credentials (fileid/rkey/token/sign).
- Mime fallback: when `content_type` is generic (`""`, `"file"`,
  `"application/octet-stream"`), fall back to
  `mimetypes.guess_type(filename)`, so a `.png` is recorded as
  `image/png` instead of `"file"`.
- `download_attachment()` now returns `(local_path, route, attempts,
  size)` (was 3 values, no size) and aborts above
  `MAX_DOWNLOAD_BYTES = 50 MB`, cleaning up the partial file.
- Ping fast path unchanged. No auto-ack was added (deliberately:
  the owner found a generic "收到，正在回…" reply stiff/robotic).

### qq_reply.py — changed
- The send lock (`claim.lock`) is now held for the WHOLE send
  (non-blocking `LOCK_EX | LOCK_NB`), not only for advancing the
  watermark. If the lock is already held, it prints
  `{"status": "already_sending"}` and exits 2 without sending.
  The pending claim is re-read after acquiring the lock; if it is
  already gone / already processed, it prints `already_sent` and
  exits 0. This fixes the race that once produced 40054005 when
  two workers (e.g. a hook worker and a cron worker) sent the
  same reply at once — observed live in our deployment.
- Send outcomes are classified: `40054005` (msg_seq already used)
  = already sent, count it and continue; `40034005` (5-minute
  window expired) = expired, do not retry, and if nothing was
  sent, advance the watermark as expired and report
  `{"status": "expired"}`. Other failures keep the pending claim
  for retry (one code-side retry, as before) and exit 1.
- Group replies now cover every `GROUP_*` event
  (`startswith("GROUP")`), not only `GROUP_AT_MESSAGE_CREATE`.
- `--skip` still advances the watermark, now under the same lock.

### qq_send.py — changed
- `upload_media()` now validates first: file must exist, be
  non-empty, and be <= `MAX_UPLOAD_BYTES = 50 MB`; otherwise it
  refuses with a plain message instead of reading a huge file
  into memory or failing mid-upload.
- On upload failure it reports only `code=… message=…`, never the
  raw response body.
- Send logic, msg_type values, file_type mapping and CLI unchanged.

### qq_patrol.sh — changed
- Health check now starts with the live process: PID file
  (`data/gateway.pid`) first, then `pgrep -f "[q]q_gateway.py"`
  (bracket pattern cannot match this script's own command line).
  `ready + process alive` = ok, regardless of systemd status.
  The original only checked `systemctl is-active`, so a healthy
  nohup gateway was reported "down".
- Recovery no longer installs a systemd unit while a gateway is
  alive. If a systemd unit is already installed in /etc, it
  restarts that service; otherwise it restarts with the same
  nohup method (`setsid … -u qq_gateway.py`), which writes a new
  PID file. If a process is alive but unhealthy and there is no
  PID file, it refuses to guess and exits 1.
- `--dry-run` still reports only and changes nothing.

### qq_restart.sh — NEW
- Safe restart: kill only the PID in `data/gateway.pid`, wait up
  to 10s (then SIGKILL if still alive), start a new gateway with
  `setsid … -u qq_gateway.py`, verify `health.json` becomes
  `ready` within ~30s. `--dry-run` reports what it would stop.
- Never uses `pkill -f qq_gateway.py`: that pattern matches the
  shell running the command and kills the caller too — this
  happened once during our live work. If there is a live gateway
  but no PID file (gateway predates the PID-file change), it
  refuses and tells the operator to stop it by PID.
- Uses `.venv/bin/python` when present, otherwise `python3`.

### README.md — changed
- File table: added `qq_restart.sh`, updated `qq_gateway.py` /
  `qq_reply.py` / `qq_send.py` / `qq_patrol.sh` descriptions.
- New "本次更新" section summarising this patch.
- Deployment step 5: warn against running systemd + nohup at the
  same time (two gateways = duplicated inbox lines/replies).
- Step 7: restart via `./qq_restart.sh`, never `pkill -f`.
- Platform limits: documented 40054005 / 40034005 handling and
  that the active-message monthly quota was NOT verified — do
  not promise a fixed number.
- New "实测状态" section (2026-12-05, same-architecture
  deployment): text send/receive, image/file send, image receive
  verified; file receive, video, voice, group media and large
  files NOT yet verified.
- Patrol section: process-first check, restart per deployment
  method, plus `qq_restart.sh` usage. Health section: PID-file
  lookup for nohup deployments.

## What was NOT changed
- `qq_claim.py`, `qq_bind.py`, `qq_health.py`: unchanged, not in staging.
- `hooks/`, `systemd/`, `requirements.txt`, `LICENSE`: unchanged.
- No `qq_notify.py` / `qq_respond.py`: those are Muse-specific
  (approval notifications, one-call responder for this VM's
  hooks/cron) and do not belong in the upstream repo.
- No `.env`, `owner.json`, token cache, or any AppID/AppSecret:
  none are in staging, and none were used here.
- No auto-ack ("收到，正在回…") was added.
- `RESUMED` handling: unchanged — a successful Resume logs
  RESUMED but does not rewrite health; left as-is until verified.
- No test suite was added (neither repo has one); verification
  below is syntax + dry-run only.

## Verification done (staging only, no push, no network calls)
- `python3 -m py_compile` passed on every `.py` in staging:
  `qq_common.py`, `qq_gateway.py`, `qq_reply.py`, `qq_send.py`.
- `bash -n` passed on every `.sh` in staging:
  `qq_patrol.sh`, `qq_restart.sh`.
- `__pycache__` cleaned after compiling.
- No secrets, no full openids, no AppID/AppSecret in any staging file.
- The original repo was only read as plain text; its files were
  not run, installed, imported or executed, and were not edited
  in place.

## What still needs a live test after the push
1. Restart the gateway with `./qq_restart.sh` and confirm READY
   and that `data/gateway.pid` exists.
2. Kill the gateway, run `./qq_patrol.sh`, confirm it restarts
   (systemd deployment: service restart; nohup deployment:
   nohup restart) and does NOT start a second gateway.
3. Drop the gateway / reconnect and confirm Resume (op 6) is
   attempted; if the server rejects it, confirm a fresh Identify
   follows and READY returns.
4. Send two workers at the same pending claim (e.g. hook + cron)
   and confirm only one sends and the other reports
   `already_sending` (no 40054005 duplicate).
5. Send a file/image from QQ and confirm the inbox record has
   no URL, correct mime, and a downloaded local file; send a
   file from QQ (file receive was not verified in our run).
6. Send a message, wait >5 minutes, confirm the reply path
   reports `expired` and advances the watermark instead of
   retrying.
