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

## 没改什么（该补丁当时的范围；后续优化轮改动见下方合并记录）

- 该补丁当时没动 `qq_claim.py`、`qq_bind.py`、`qq_health.py`、hooks、systemd、requirements、LICENSE（2026-12-09 优化轮后来改了其中大部分，见下方）。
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
# 合并记录（已合入 main）

以下内容替代原来过期的 staging 章节（曾写“NOT pushed yet”）。两次更新均已合入 main：

- **PR #1（2026-12-09 合并，`1e21b071a88617181fbf77879aad1aaae6440031`）**：官方机器人扫码绑定（`qq_qr_bind.py` + `qr/qq_qr_bridge.mjs`，`@tencent-connect/qqbot-connector@1.2.0`）、Hook 自动唤醒修复（`qq-inbox-watch.sh` 每 5 秒、`qq-gateway-patrol.sh` 每 60 秒，实际注册进 Muse）、快捷回复 `qq_worker.py` 与 `OPTIMIZATION.md`。分支 `feat/qr-bind-and-auto-wake`，提交 `fe48bb2533d10d59160e8bd7ccc4d868fe613283`，基于 main `90cc833`，10 个文件、+757 行。
- **PR #2（2026-12-09 合并，`c9db2e9d72edb127487346ca6c32323d820b35a4`）**：README 更新——扫码绑定写成推荐方式，补了 `qq_worker.py` 和“Hook 必须实际注册”的提醒，补了 2026-12-09 实测状态。
- **优化轮（2026-12-09，见 `OPTIMIZATION_TODO.md` / `OPTIMIZATION.md`）**：A 组（worker 先看后认领、混合连发不丢、认领锁重试、超时按窗口裁剪、发送失败分类、健康新鲜度）、B 组（每次心跳写健康、重连退避、有序队列与去重、看门狗、共享 HTTP 会话与重试、token 缓存加锁、巡检/重启新鲜度校验与重启锁）、C 组（凭据文件 600 原子写、扫码总超时与子进程清理、重绑失效 token 缓存、QR 图全路径删除、owner 冲突保护、依赖钉死上限）、D 组（Hook 默认路径改 `~/workspace/qq-muse-bridge`、Hook 节流绕过、巡检首次失败即唤醒、systemd 单元模板参数化）。已直接推送到 main（`8063015f` 19 个文件 + `ffe046a5` 补推 `OPTIMIZATION.md`）。曾建的每分钟扫 worker 定时任务 `qq-worker-sweep` 同日已删，不设 cron 扫 worker，5 秒收件唤醒 Hook 就是主路。
- **推送后修复（2026-12-10，`cab544b8`，直接推送到 main，基提交 `ffe046a5`）**：`qq_gateway.py` 断线重连 Resume 成功时刷新健康（bot 名从上一次 `health.json` 恢复，`RESUMED` 上 `touch_health(force=True)`，否则健康变旧、巡检误判掉线）；`qq_patrol.sh` 与 `qq_restart.sh` 启动网关时关掉 fd 9（`9>&-`），不占 restart lock。3 个文件已从 main 读回核对。
- **systemd + 看门狗迁移（2026-12-12，直接推送到 main，基提交 `7230e1f0`）**：参考 chuzzhang/muse-qqbot，本机网关从 nohup 迁到 `qq-gateway.service`（`Restart=always`/`RestartSec=5`/`WantedBy=default.target`，`ExecStart` 加 `-u`）；新增看门狗 Hook `hooks/qq-gateway-watchdog.sh`（60 秒纯代码轮询，每轮刷新 `data/proxy.env` 600 不打印值，单元被环境刷新清掉时自动重装并 enable，已有网关进程时只 enable 不启动防双开，与巡检共用 restart.lock，失败 wake 10 分钟节流）；systemd 模板注释、README、OPTIMIZATION.md 同步更新，写明 VM 被杀仍会断、不是常开方案。迁移实测：停 nohup 确认进程消失后 `enable --now`，服务 enabled/active、单进程、health ready、收件 18/18 积压 0，未回滚；看门狗 Hook 注册后 dry_run silent 并启用。
- **代理失效（407）修复（2026-12-14，直接推送到 main，基提交 `c7d52f4d`）**：看门狗 Hook 自身环境代理轮换失效（407）后盲目覆盖 `data/proxy.env`，且 `qq_common.py` 用文件值覆盖进程环境，QQ 发送连败 3 次。修复：`qq_common.py` 环境变量优先、`proxy.env` 只填缺失；看门狗刷新前验证候选代理隧道可用（有界请求 `https://bots.qq.com/`，407/连接失败不覆盖，候选未变化不重复验证）；`qq_patrol.sh` / `qq_restart.sh` nohup 拉起网关前验证继承代理，失效则清环境变量回退文件。同日 live 复查发现 Hook 环境代理凭据只在 Hook 上下文有效、刷新仍污染文件，看门狗刷新改默认关闭（`QQ_WATCHDOG_REFRESH_PROXY=1` 才开），`proxy.env` 由 agent 环境维护，看门狗保持禁用待确认。README、OPTIMIZATION.md 同步记录。
- **借鉴微信桥（2026-12-15，直接推送到 main，基提交 `3da709ab`）**：参考 luolin1028/wechat-clawbot-bridge，只借做法不接微信。新增慢确认 `qq_slow_ack.py`（>60 秒未正式回复纯代码发一次「正在处理」，与正式回复共用认领锁协调 seq、只尝试一次、Hook 上下文禁止刷新 `data/proxy.env`）、长任务心跳/租约 `qq_touch_processing.py`（认领救援须心跳过期且租约结束，Hook 租约存活不重复唤醒）、集中配置 `bridge_config.json`（认领/回复/健康/Hook 共用，写错钳制回退）、认领 light/full 分级、发送结果 journal `data/send_journal.jsonl`、离线契约测试 `tests/test_contract.py`（16 项全过，不联网不真发）。README、OPTIMIZATION.md 同步更新；网关未重启，改动在认领/回复/Hook 路径即时生效。
- **agent 上下文自动刷新 proxy.env（2026-12-14，直接推送到 main，基提交 `9f35a232`）**：看门狗不刷新后 `data/proxy.env` 靠手动维护，代理轮换后 systemd 网关重启可能用到旧值。`qq_common.py` 新增：import 时快照进程原有环境代理（文件填缺失之前）；带环境代理的进程在 QQ API 请求拿到正常响应（HTTP <400）后，把已证明可用的代理组合原子写回 `data/proxy.env`（600、内容相同不写、每进程至多一次、失败不影响发送、不打印值）；无环境代理的 systemd 网关永不写该文件。哨兵值离线验证四场景通过（agent 写入一次且 600、systemd 不动文件、407 不刷新、写失败被吞），未真发 QQ、网关未重启。README、OPTIMIZATION.md 同步记录。

## 没改什么（截至本轮优化后）

- `qq_bind.py`、`LICENSE`、`.env.example` 没动（`.env.example` 里 `QQ_ENV_FILE` 的说明已与 `qq_qr_bind.py` 的实际行为一致）。
- 没带任何 `.env`、owner、token、AppID/AppSecret 或 `data/` 运行时文件。
- 没加“收到，正在回…”这种自动确认回复。
- 网关仍只走官方路线：不冒充个人 QQ 号，不用 OneBot / NapCat / Lagrange。

## 推送后还需要在真机上验证

1. 用 `./qq_restart.sh` 重启网关，确认 READY 且 `data/gateway.pid` 存在，`qq_health.py` 返回 `gateway_fresh: true`。
2. 杀掉网关再跑 `./qq_patrol.sh`，确认能重启且不会起第二个网关。
3. 断网重连，确认先走 Resume，失败再走全新 Identify；重连退避生效，不出现重连风暴。
4. 两个 worker 同时抢同一条消息，确认只发一次；混合连发（快捷 + 开放性）确认开放性消息不丢。
5. 从 QQ 发图片/文件，确认收件箱记录里没有下载链接、类型正确、同名附件不互相覆盖。
6. 消息超过 5 分钟再回复，确认返回过期并推进水位，不再重试。
7. 扫码重绑后确认旧 token 缓存已失效；扫码中途取消/超时确认 QR 图已删、Node 子进程已退出。
