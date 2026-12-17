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

---

## 优化轮：OPTIMIZATION_TODO.md A–D 组（2026-12-09，jack 选“全部都改”）

按 A、B、C、D 顺序逐项实施，已推送到 main（2026-12-09 直接推送，`8063015f` 19 个文件 + `ffe046a5` 补推 `OPTIMIZATION.md`，见 `PATCH_NOTES.md` 合并记录）。
每组后都跑了：`python -m py_compile`（改动的 .py）、
`node --check qr/qq_qr_bridge.mjs`、`bash -n hooks/*.sh`、
`qq_worker.py --once --dry-run`、`qq_health.py`。

### A 组：worker / 认领 / 回复（全部完成）

- A1：worker 先看（peek）后认领；含 `needs_agent` 记录或多会话快捷
  连发的整轮留给 Muse；误认领的释放认领且不推进水位。
- A2：混合连发不再丢开放性消息（见 A1 的留轮规则）。
- A3：`qq_claim.py` 重写为非阻塞锁 + 短重试；`qq_reply.py` 捕获
  `subprocess.TimeoutExpired` 为结构化失败。
- A4：`qq_reply.py` 发送前按会话逐条查年龄，发送超时裁剪到剩余窗口。
- A5：`qq_send.py` 多种媒体混用报错、失败只打 code/message、上传失败
  不重复上传。
- A6：worker 图片说明用每认领唯一的临时文件，不再共用 `/tmp/qq_reply.txt`。
- A7：`qq_health.py` 增加 `gateway_age_secs`、`oldest_unprocessed_age_secs`、
  `pending_age_secs`、`gateway_fresh`、`backlog_expiring`；健康超过约 60 秒
  视为不新鲜。
- A8：worker 快捷路径输入归一化；机器人名从 `data/health.json` 读。

### B 组：网关可靠性（全部完成）

- B1：健康在每次心跳和每次分发时重写（10 秒节流），带 `last_seq` /
  `last_dispatch_at`；巡检/重启要求健康新鲜，不只看 state 字符串。
- B2：干净返回（op 7 / op 9 / 服务端关闭）也退避；短会话（<60 秒）
  按退避等待，长会话才重置退避。
- B3：事件走单一 `asyncio.Queue` 保序；去重 seen-set 上限 1000、TTL 300 秒；
  附件文件名带 msg_id（或 uuid），同名同秒不再互相覆盖。
- B4：连接与 Hello 超时 15 秒；看门狗约 2 倍心跳间隔无帧即断线重连。
- B5：心跳失败记日志、置位，读循环随即断开重连，不再等超时。
- B6：共享 `requests.Session`；429/5xx 最多重试 3 次、指数退避、尊重
  `Retry-After`（上限 10 秒）；token 缓存刷新在 flock 下；
  `get_gateway_url` 保留原始错误。
- B7：附件下载只试一次代理再直连（旧计划代理试两次浪费约 32 秒），
  各次尝试共用一个 Session。
- B8：巡检与重启都用 `data/restart.lock` 加锁；重启前健康写 `starting` +
  `restarted_at`，验证要求 `updated_at` 更新于该时间戳之后；PID 用
  `/proc/<pid>/cmdline` 核对确实是网关；停进程等 10 秒再 SIGKILL。

### C 组：扫码绑定与安全（全部完成）

- C1：凭据文件原子写且从创建起就是 600（`os.open` 0o600 + replace）：
  `.env`、`qr_bind.json`、token 缓存、owner、ack 状态、QR PNG（先建 600
  空文件再由 PIL 写入）。
- C2：每次扫码尝试总超时默认 10 分钟（`--timeout` 可调，与 `qq_bind.py`
  一致）；超时或退出时杀整个 Node 进程组（`start_new_session=True` +
  `killpg`）；`proc.wait()` 本身也限 5 秒；Node 子进程每 5 秒检查父进程
  PID，父进程死后自行退出。
- C3：重绑成功删除 `data/token_cache.json`；缓存同时记录 AppID，
  AppID 不一致视为缓存未命中。
- C4：QR PNG 在所有退出路径删除：成功、过期、失败、Ctrl-C、SIGTERM
  （信号处理 + `finally`）。
- C5：扫码未返回 userOpenid 时状态为 `bound_no_owner` 并提示跑
  `qq_bind.py`；已有不同 owner 时不覆盖，除非 `--force`。
- C6：已装连接器验版本（须等于 1.2.0，否则重装）；有 lockfile 时用
  `npm ci --ignore-scripts`；`requirements.txt` 加上限
  （websockets>=12,<18、requests>=2.31,<3、qrcode[pil]>=7.4,<8）；
  `qq_qr_bind.py` 的兜底 pip 安装用同一钉死版本。
- C7：`RuntimeError` 按 `--attempts` 重试、短退避；`last_error` 每条
  路径都记录；`.env` 存在但读不了是 loud 失败，不再当空文件处理。
- C8：`.env` 解析容忍 `export` 与空格（正则）；写后断言每个键恰好
  一行；写前校验 AppID/AppSecret 格式；`qq_qr_bind.py` 尊重
  `QQ_ENV_FILE`（与 `.env.example` 说明一致）。

### D 组：Hook / 部署 / 文档（全部完成）

- D1：仓库内 Hook 脚本默认路径改为 `${HOME}/workspace/qq-muse-bridge`；
  收件箱文件缺失时 loud 失败（记日志 + 唤醒，30 分钟节流一次）；
  grep 确认仓库内不再有 `~/qq-muse-bridge` 默认路径。
- D2：worker 归属已定——不设 cron 扫 worker。2026-12-09 优化实施时
  曾建过每 1 分钟的 `qq-worker-sweep`，同日 jack 认为没必要，已删
  除该定时任务。收件唤醒 Hook（5 秒轮询）就是主路，worker 只是
  可选的手动工具，需要时跑 `qq_worker.py --once`；过期记录走
  `qq_reply.py --skip`（A 组已实现）。README 已同步该决定。
- D3：60 秒节流在两种情况下绕过：待处理认领已过期（≥180 秒），或
  自上次唤醒后 `processed` 未推进（上次唤醒没产生回复）。
- D4：巡检 Hook 头部重写——按本机已装的监督方式重启并验证 ready，
  不再声称会重装单元。
- D5：监督决定写明——本机保持 nohup/exec + 巡检，不装 systemd 单元
  （2026-12-12 已改：切 systemd + 看门狗，见下方迁移记录）；
  单元模板参数化（`@BRIDGE_DIR@` / `@DEPLOY_USER@`），补 `User=`、
  `PIDFile=data/gateway.pid`、`StartLimitBurst=3` /
  `StartLimitIntervalSec=60`。
- D6：README 部署章节引入一个 `$BRIDGE_DIR` 变量贯穿全文，附 3 行
  路径检查清单。
- D7：`PATCH_NOTES.md` 过期后半部分已替换为合并记录（PR #1、PR #2、
  合并提交与日期），“没改什么”列表已按现状刷新。
- D8：巡检首次失败即唤醒，重复唤醒节流从 30 分钟改为 10 分钟。

### systemd + 看门狗迁移（2026-12-12）

- 背景：主机/VM 空闲被杀导致 QQ 反复断线，巡检只能在 VM 醒来后
  约 10 秒拉起。参考 chuzzhang/muse-qqbot（systemd 服务 + 60 秒
  看门狗、单元被环境刷新清掉时自动重装），jack 批准把本机网关
  从 nohup 迁到 systemd + 看门狗。明确边界：VM 被杀期间仍会断，
  此迁移只让醒着时自愈更快（进程崩溃约 5 秒拉起），不是常开方案。
- 新增 `hooks/qq-gateway-watchdog.sh`（纯代码，60 秒轮询）：每轮从
  自身环境刷新 `data/proxy.env`（原子写、600、不打印值；环境无
  代理变量时不覆盖已有文件）；单元缺失或服务非 active 时渲染
  模板重装、daemon-reload、enable；防双开——已有网关进程（PID
  文件 + cmdline 核对，pgrep 兜底）时只 enable 不启动，无进程才
  `enable --now` 并验证 active + health ready + 单进程；与巡检
  共用 `data/restart.lock` 防并发自愈；健康 silent，自愈失败才
  wake，重复 wake 10 分钟节流；dry-run 不改状态。
- systemd 模板注释更新为本机已切 systemd + 看门狗、禁止双开、
  VM 被杀仍会断；`ExecStart` 加 `-u` 让 journal 日志不缓冲。
- 迁移实测：备好 proxy.env 与渲染单元（暂不 enable）→ 临时停
  巡检 Hook 防竞态 → 停 nohup 并确认进程消失 → `enable --now`。
  服务 enabled/active、单进程、health ready 新鲜、收件 18/18
  积压 0，未回滚。看门狗 Hook 已注册，dry_run silent 后启用；
  原有三个 Hook 不受影响。未验证：`/etc` 单元被清后的自动重装
  全链路，待下次环境刷新实测。

### 跳过 / 偏差

- 无跳过项。D2 的 cron 已撤销：TODO 要求 30 秒，调度器最短只支持
  1 分钟，曾按 1 分钟建任务（`qq-worker-sweep`），2026-12-09
  00:40 jack 认为没必要，已删除该定时任务，原因记于 D2。
- 未动：`~/hooks/scripts/` 下已安装的 Hook 副本——仓库内脚本已更新，
  已安装副本仍是旧版，需主代理重新安装/注册后才生效。

### 验证（每组后）

- A 组：`py_compile` / `node --check` / `bash -n` 通过；
  worker dry-run `{"action": "idle", "claim": "empty"}`；`qq_health.py`
  exit 1，当时网关健康已 938 秒未更新，`gateway_fresh: false`——新
  鲜度检查按设计工作（旧版网关代码不刷新健康）。
- B 组：同上三项通过；巡检 dry-run 正确报
  `down: health_state=ready health_age=1026s gateway_alive=yes`——旧版
  只看 state 会误判为正常；worker dry-run idle；health exit 1（同上）。
- C 组：同上三项通过；`qq_qr_bind.py --help` 显示 `--timeout` /
  `--force`；`--status` 正常（env/owner 均 present）；已装连接器
  1.2.0，`_ensure_connector()` 返回 True；worker dry-run idle；
  `qq_health.py` exit 0（主代理其间重启了网关，健康 age 4 秒）。
- D 组：同上三项通过；连接器 1.2.0；grep 确认无 `~/qq-muse-bridge`
  默认路径残留；worker dry-run idle；`qq_health.py` exit 0
  （`gateway_age_secs` 33，`gateway_fresh: true`，backlog 0）。
- 全程未向 QQ 发送任何消息，未认领真实收件箱消息，未运行
  `qq_gateway.py`，未运行 `qq_qr_bind.py` 绑定流程，未打印任何密钥、
  token、AppID、AppSecret 或完整 openid。

## 还剩的风险

- Muse Hook 轮询是 5 秒一次，不是实时推送；QQ 消息仍可能晚几秒才回，
  但已在 5 分钟窗口内。
- 网关离线期间的消息按平台规则会丢，巡检 Hook 只能做到发现后重启，
  不能补发。
- `qq_worker.py` 的归属已定（见下方 D2）：不设 cron 扫 worker，
  收件唤醒 Hook（5 秒轮询）就是主路。快捷路径和 Muse 回复的归属
  已划清：worker 只回确定性消息，开放性问题一律留给 Muse。

## 推送后修复（2026-12-10，`cab544b8`，直接推送到 main）

推送后巡检 fail-wake 跟着一次网关终止，三处本地改动补推：

- `qq_gateway.py`：`run_session()` 启动时从上一次 `health.json` 恢复
  bot 名；`RESUMED` 事件上 `touch_health(force=True)`。resumed 会话
  永远收不到 READY，没有这处修复，`health["bot"]` 为空、
  `touch_health()` 直接 no-op，健康文件会变旧，巡检会误判网关已掉线。
  该代码路径尚未在真实运行中观察到（当前会话是正常走到 READY 的）。
- `qq_patrol.sh:197`、`qq_restart.sh:118`：启动网关改成
  `setsid ... 9>&- &`，关掉 fd 9，不让网关子进程一直占着 restart lock。
- 语法检查通过：`py_compile qq_gateway.py`、`bash -n qq_patrol.sh qq_restart.sh`。

## 代理失效（407）修复（2026-12-14）

- 事件：QQ 发送连败 3 次，原因是 `data/proxy.env` 里的代理返回
  407 Proxy Authentication Required；发送进程改用自身环境代理后
  成功。核实：文件里的代理隧道已失效、agent 环境代理有效，两者
  不同——看门狗 Hook 每 60 秒从自身环境刷新 `proxy.env`，说明
  Hook 环境的代理与 agent 环境不一致且已轮换失效。看门狗被临时
  禁用，`proxy.env` 用当前有效环境代理刷新（600）。网关全程
  ready、单进程，未重启。
- 根因两层：① 看门狗盲目覆盖——候选代理不验证可用性就写文件；
  ② `qq_common.py._load_proxy_file()` 用文件值覆盖进程环境变量，
  环境里有新鲜有效代理的进程也被失效文件拖死（systemd 服务没有
  环境代理、依赖文件，这条路本身没错）。
- 修复：① `qq_common.py` 改为环境变量优先、`proxy.env` 只填缺失
  （与 `_load_env_file` 一致，空值也算缺失）；② 看门狗刷新前验证
  候选代理：候选与现有文件相同则跳过（不每分钟重复验证），不同
  时用候选代理对 `https://bots.qq.com/` 做 8 秒有界请求，源站
  任意 HTTP 状态码算隧道通，407/连接失败（000）算失效、保留现
  有文件并记日志（不唤醒）；候选只经环境变量传给 curl，不打印、
  不 source，密码含 `$` 等字符安全；dry-run 不改状态语义不变。
  ③ `qq_patrol.sh` / `qq_restart.sh` 用 nohup 拉起网关前同样验证
  继承的代理，失效则清掉代理环境变量，让 `qq_common.py` 回退
  `data/proxy.env`（systemd 路径无环境代理，不受影响）。
- 验证：`bash -n` 三个脚本、`py_compile qq_common.py` 通过；
  环境优先/文件填缺失用哨兵值实测均符合预期（只报布尔，不打印
  真实值）。
- live 复查（同日）：重新启用看门狗后 dry_run silent，一轮 live
  轮询刷新了 `proxy.env`（候选在 Hook 上下文内验证通过），但从
  agent 上下文测文件代理隧道仍不通（连接失败），agent 环境代理
  则通；两者同代理主机/端口、凭据不同。结论：Hook 环境代理凭据
  只在 Hook 上下文有效，验证在 Hook 内做救不了——看门狗刷新改
  默认关闭（`QQ_WATCHDOG_REFRESH_PROXY=1` 才开，验证逻辑保留），
  `proxy.env` 由 agent 环境维护并已恢复为有效代理（隧道复查通，
  600）；看门狗保持禁用待确认后再启用（启用后只做单元自愈，
  不再碰 proxy.env）。网关全程 ready、单进程、未重启。

## agent 上下文自动刷新 proxy.env（2026-12-14）

- 背景：看门狗刷新 `data/proxy.env` 已默认关闭（Hook 环境代理凭据
  只在 Hook 上下文有效），文件改由 agent 环境维护，但此前靠手动；
  代理轮换后 systemd 网关（无环境代理、只读文件）重启可能用到旧值。
- 机制（`qq_common.py`）：import 时在 `_load_proxy_file()` 填缺失之前
  快照进程原有环境代理，区分「agent 上下文带新鲜代理」与「systemd
  只有文件填入的代理」。`_http_json()` 拿到正常响应（HTTP <400；
  QQ 层错误也证明隧道通，407 不触发）后，
  `_refresh_proxy_file_from_env()` 把已证明可用的有效代理组合
  （环境优先、含文件填缺失部分）原子写入 `data/proxy.env`
  （临时文件 600 + replace，不打印值）；内容相同不写，每进程至多
  一次，不在 import 时写，刷新失败吞掉异常不影响发送。要求原环境
  有真正的出口代理（http/https/all_proxy），只有 NO_PROXY 不触发。
- systemd 网关进程 import 时无环境代理，永不写该文件，不会清空
  或覆盖；它仍靠文件填缺失拿到代理。
- 验证：`py_compile qq_common.py` 通过；哨兵值离线四场景（假
  session，不真发 QQ、不打印真实值）：agent 环境成功响应后写入
  且模式 600、第二次成功不重写、import 不写；无环境代理进程
  文件原样不动；407 响应不刷新；目标路径不可写时异常被吞、
  响应正常返回。网关未重启。

## 借鉴微信桥 wechat-clawbot-bridge（2026-12-15）

- 背景：jack 发来 luolin1028/wechat-clawbot-bridge（微信 iLink 桥），
  明确只是借鉴到现有 QQ 项目、能用就加、同步更新 GitHub 与文档。
  逐项对照后，QQ 这边已有认领锁/防重复发送/发送失败分类/健康检查/
  快捷回复/5 秒 Hook，不照搬；只补确实缺的五项。
- 慢确认（`qq_slow_ack.py` + Hook 调用）：消息 >60 秒未正式回复才
  纯代码发一次「正在处理，请稍等一会 ✨」，240 秒后不再发，不推进
  水位。即时确认不借（本项目定过不发无意义「收到」）。与正式回复
  共用 claim.lock 且正式回复在锁内选 seq：慢确认 seq 1 记 ack_state，
  正式回复自动 seq 2；每条只尝试一次，失败/未知不重试但仍记 seq 已
  占用，避免正式回复撞 40054005 被当重复丢掉。Hook 上下文发送禁止
  刷新 `data/proxy.env`（`QQ_NO_PROXY_REFRESH=1`，Hook 代理凭据只在
  Hook 内有效，写文件会污染网关回退，见 2026-12-14 代理修复）。
- 长任务心跳/租约（`qq_touch_processing.py`）：worker 每约 60 秒刷
  心跳、长阻塞前 `--for <秒>`；`qq_claim.py` 救援重认领须心跳过期
  且租约结束，Hook 租约存活时静默不重复唤醒。`qq_health.py` 新增
  `pending_lease_remaining_secs`，pending_age 改按最后心跳算。
- 集中配置 `bridge_config.json`：passive_window / claim_stale /
  slow_ack / gateway_stale / backlog_expiring / worker_touch /
  max_claim_lease，认领、回复、健康、Hook、慢确认共用；缺失/写错
  回退默认、数值钳制（被动窗口最高 300 秒）。
- 认领分级：单条、无附件、纯打招呼/应答/哈哈才 `tier=light`，其余
  `full`；只是建议元数据，不丢消息。
- 发送 journal：`qq_reply.py` 每次发送结果追加
  `data/send_journal.jsonl`（时间/结果/seq/延迟，无内容/openid），
  超 1000 行裁到 500 行。
- 没借：linger 常驻（QQ 被动窗口 5 分钟、worker 执行提前结束，
  收益对不上风险）、inbox 归档（当前量小，水位重写有竞态风险，
  等量大再做）、微信协议与媒体 AES 上传（QQ 官方接口已有）。
- 验证：`tests/test_contract.py` 离线 16 项全过（配置默认/钳制/
  类型错误、分级 5 例、租约挡救援与过期可重认领、慢确认年轻不发/
  只尝试一次/seq 记账/水位不动）；py_compile 与 bash -n 通过；
  真机 `qq_health.py` ready、积压 0，慢确认在无积压时 sent=0；
  新版 Hook 脚本已部署到实际注册位置。网关未重启（本次改动都在
  认领/回复/Hook 路径，下条消息即生效）。

## 网关接线层三条静默丢消息修复（2026-12-17，分支 fix/leftover-issues）

按 README 评审的第一档顺序（阻塞读循环 / 心跳 ACK / 发送无三态契约）
移植微信桥已合入的做法。共同点：宁可多一条「未知」记录，也不要让
一条消息在没有任何痕迹的情况下消失。

- ① inbox 落盘不可靠 + 去重先于落盘（`qq_gateway.py`、`qq_common.py`、
  `qq_claim.py`、`qq_worker.py`）
  - `append_jsonl_durable()`：`os.write` + `fsync`，inbox 行在函数返回
    前已落盘。原来是缓冲 `open("a").write()`，进程被杀时行还在页缓存。
  - seen-set 改为「预留 / 提交 / 回滚」：`_is_duplicate()` 只预留，
    inbox 行落盘成功后才 `_commit_seen()`；处理中抛异常则 `_abort_seen()`，
    平台重投还能正常进来。原来先记 seen 再落盘，落盘失败就把该 msg_id
    永久当重复吞掉。
  - 代码直回的 ping 改到落盘之后发出：先回复再丢消息等于用户被答了、
    桥里却没有这条记录。
  - `qq_claim.py` / `qq_worker.py` 遇到不可解析的尾行停在它前面，不再
    `continue` 跳过——跳过后水位会越过它，那条消息就永久丢了；
    claim 输出增加 `corrupt_tail`，`through_line` 按实际解析成功的行数算。
- ② 心跳只发不校验 op11 ACK（`qq_gateway.py`、`qq_health.py`）
  - 新增 `AckTracker`（纯类，可离线测试）：ping 时间、ACK 时间、
    是否已 ACK、deadline（ping + 2 个间隔）。
  - 心跳循环发 op1 后等 op11：`wait_for(ack_event, deadline)`，超时且
    `overdue()` 为真就记日志、`hb_failed`、按 Resume 重连。半死连接
    以前会一直「ready」，平台不重放离线消息。
  - 读循环 op 11 记 `last_ack_at` 并写 health；`qq_health.py` 新增
    `gateway_last_ack_at` / `gateway_last_ack_age_secs` / `gateway_ack_stale`。
  - 会话结束（op7 / op9 / watchdog / 心跳失败）先 `await queue.join()`
    有界排空（20 秒）再 `consumer.cancel()`；原来直接取消，队列里已
    接受的事件全部丢弃。另外 consumer 意外退出也会触发重连。
- ③ 发送路径没有三态契约（`qq_common.py`、`qq_send.py`、`qq_reply.py`）
  - `qq_common` 新增 `SEND_OK=0` / `SEND_NOT_SENT=2` / `SEND_UNKNOWN=3`
    与 `TransportError`：只有传输层失败/超时算「未知」，缺凭证、平台
    4xx 明确拒绝算「未发出」，可以重试。
  - `qq_send.py` 按三态返回退出码；5xx（网关已收下但没给结果）与消息
    POST 的传输异常返回 3，不返回 1。
  - `qq_reply.py` outcome 从 sent/already_sent/expired/failed 扩成
    sent/already_sent/expired/not_sent/unknown。unknown 视为已结算：
    写 journal、推进水位、清 pending，但绝不重发（可能已送达，重发
    就是给用户重复消息）；只有 not_sent 保留 pending 交给下一轮。
    子进程超时也算 unknown（原来算 failed，会重发）。
  - journal 先写后截断：`journal_send("attempt", ...)` 在每次子进程
    调用之前落盘，结果之后再写一条；`attempt` 没有配对结果即说明
    崩溃在发送中，按未知处理。水位写 `write_text_atomic()`（tmp →
    fsync → replace → 目录 fsync），`_finish_locked()` 只在 journal
    落盘之后执行。
  - 网关代码直回 `_code_send()` 同样走三态：明确拒绝重试一次，未知
    只记 journal 不再重发，每次尝试都进 journal。
- 验证：新增 `tests/test_wiring.py` 47 项离线用例（durable append /
  原子写 / journal 裁剪与顺序、seen 预留-提交-回滚、append 失败仍可
  重投、ACK 超时判定、三态映射 7 例、unknown 结算 vs not_sent 保留、
  超时算未知、尾行撕裂不跳过）；`tests/test_contract.py` 原 17 项全过；
  全部 py_compile 通过。未连真机（本次只改接线/发送/落盘路径）。
