# 优化记录（本地，未改上游协议）

日期：2026-12-09
问题：网关 READY、收件箱有 wake=true 的主人消息，但 Muse 没回。
根因：上游把“唤醒 Muse”完全交给 Muse Hook（`hooks/qq-inbox-watch.sh`
每 5 秒查收件箱），而这台 Muse 上根本没注册过这两个 Hook。
`~/hooks/scripts/` 是空的，`hooks.list` 也是空的。收发本身没坏。

## 参考了哪些项目（思路，不是照抄代码）

- `tencent-connect/dsh-qqbot`：网关和 Agent 循环在同一宿主里，
  消息不需要靠外部唤醒才被注意到。扫码绑定那层也是按它的做法，
  用官方 `@tencent-connect/qqbot-connector@1.2.0` 的 `startQrConnect`。
- `AstrBot`（+ NapCat / OneBot 链路）：`QQ -> 适配器 -> 框架 -> 模型
  -> 适配器 -> QQ`，带队列、每条消息一个追踪号、去重、按阶段分配
  超时预算。借鉴：追踪号、阶段日志、幂等、超时预算。
- `octop-gateway` / `pi-qq-bridge`：统一通道 + 回复预算 + 快捷路径。
  确定性消息由代码在 2-4 秒内回，不等模型；开放性问题才走模型。
  借鉴：快捷路径、5 分钟被动回复窗口当硬预算。

没有用的路线：个人号扫码登录（NapCat / Waylay 那种）。
jack 定的是官方机器人扫码绑定，这一点没变。

## 改了什么

1. **Hook 正式注册进 Muse（最关键的一步）**
   - 复制 `hooks/qq-inbox-watch.sh`、`hooks/qq-gateway-patrol.sh`
     到 `~/hooks/scripts/`。
   - 修了一个上游默认路径的坑：脚本默认 `~/qq-muse-bridge`，
     实际部署在 `~/workspace/qq-muse-bridge`，已改成后者，
     否则 Hook 永远找不到收件箱、永远 silent。
   - 注册：`qq-inbox-watch` 每 5 秒，`qq-gateway-patrol` 每 60 秒。
   - 干跑验证：inbox-watch 正确 wake（total=2, processed=1,
     new_wake=1）；patrol 正确 silent（gateway ready, process alive）。
   - 已启用。启用后第一次 live 轮询就 wake 了，
     后续轮询显示 `worker in progress pending_age=1s`，
     说明去重（60 秒内同一 total 不重复唤醒 + pending 180 秒保护）
     在工作。

2. **新增 `qq_worker.py`：快捷路径 + 追踪日志**
   - 每 2 秒轮询一次收件箱（`--once` / `--dry-run` 可单次测试）。
   - 认领走现成的 `qq_claim.py`（flock + `processed.txt` 水位），
     一条消息只回一次，崩了也不丢。
   - 快捷路径只回确定性内容：ping、你好、hello、hi、在吗、在么、状态。
     其他一律留给 Muse，不用套话敷衍。
   - 形象 / 头像请求：只有 `data/avatar.json` 配好可读的图片文件时
     才用 `qq_reply.py --image` 发；没配就留给 Muse，不编文件路径。
   - 超时预算：被动回复窗口约 300 秒，超过 240 秒的消息不再尝试
     发送，留给 Muse 如实说明过期，而不是假装回了。
   - 日志：`data/worker.log`，每条只记 trace（平台消息 id 后 8 位）、
     阶段、耗时，不记 openid 全文、不记密钥。

3. **没改的东西**
   - 没改 `qq_gateway.py` / `qq_reply.py` / `qq_claim.py` 的协议逻辑。
   - 没改扫码绑定：仍是官方机器人扫码，`qq_qr_bind.py` + `qr/` 不变。
   - 没加“收到，正在回…”那种通用自动确认。PATCH_NOTES 里主人
     觉得那句很生硬、很机器人，已有定论，不加。

## 验证

- `qq_worker.py --once --dry-run`：语法通过，认领状态正常。
  当时正好有 Hook 唤醒的 worker 在处理积压，返回 `already_claimed`，
  说明去重保护生效，没有重复认领。
- Hook 日志（`hooks.logs qq-inbox-watch`）：dry-run wake、live wake、
  随后 `already woke for total=2 recently`、`worker in progress`，
  均符合预期。

## 还剩的风险

- Muse Hook 轮询是 5 秒一次，不是实时推送；QQ 消息仍可能晚几秒才回，
  但已在 5 分钟窗口内。
- 网关离线期间的消息按平台规则会丢，巡检 Hook 只能做到发现后重启，
  不能补发。
- `qq_worker.py` 目前是手动 / 单次模式，没有做成常驻 systemd 服务，
  避免和 Hook 的唤醒重复回消息。如需常驻，需先把快捷路径和 Muse
  回复的归属划清楚，再启用。
