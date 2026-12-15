# QQ 官方机器人桥接 Muse（qq-muse-bridge）

把 QQ 官方开放平台机器人桥接到 Muse：用户在 QQ 私聊或群里 @机器人 发消息，Muse 收到后处理并回复。

**只走官方路线**：QQ 开放平台机器人（AppID/AppSecret + WebSocket 网关）。不冒充个人 QQ 号，不使用 OneBot / NapCat / Lagrange 等个人号非官方协议端。

> 本仓库只包含桥接代码与部署模板，不包含任何真实凭据、token、openid 或运行时数据。凭据请按下方说明自行申请并存放在本机，不要提交到 Git。

## 本次更新（见 PATCH_NOTES.md）

- **借鉴微信桥（2026-12-15，参考 luolin1028/wechat-clawbot-bridge，只借做法不接微信）**：① 慢确认：消息超过 60 秒还没正式回复时，收件 Hook 纯代码发一次「正在处理，请稍等一会 ✨」（`qq_slow_ack.py`，不推进水位、不唤醒模型；仍不做即时「收到」确认）；它与正式回复共用认领锁并协调 msg_seq（慢确认用 seq 1 并记入 ack_state，正式回复自动用 seq 2），每条消息最多尝试一次，发送结果未知也不重试、不会吃掉正式回复。② 长任务心跳/租约：worker 长任务每约 60 秒跑 `qq_touch_processing.py`，长阻塞调用前 `--for <秒>` 写租约；认领过期救援必须等心跳过期且租约结束，Hook 在租约存活时不重复唤醒。③ 超时/租约常量集中到 `bridge_config.json`（被动窗口、认领过期、慢确认、健康过期等，认领/回复/健康/Hook 共用，写错自动钳制/回退默认）。④ 认领分级：纯打招呼/应答/哈哈且无附件标 `tier=light`（可简短回），其余一律 `full`。⑤ 发送结果记入 `data/send_journal.jsonl`（只记时间/结果/序号/延迟，不记内容/openid）。⑥ 新增离线契约测试 `tests/test_contract.py`（不联网、不真发）。没借的：即时确认（本项目早已定为不发无意义「收到」）、linger 常驻 worker（QQ 被动窗口只有 5 分钟且 worker 执行会提前结束）、微信 iLink 协议本身。

- **代理失效（407）修复（2026-12-14）**：看门狗 Hook 自身环境的代理轮换失效（407 Proxy Authentication Required）后，每轮盲目覆盖 `data/proxy.env`，且 `qq_common.py` 用文件值覆盖进程环境，导致环境里有新鲜有效代理的发送进程也被失效文件拖死、QQ 发送连败 3 次。修复三处：`qq_common.py` 改为环境变量优先、`proxy.env` 只填缺失（systemd 无环境代理时仍用文件）；看门狗刷新前先验证候选代理隧道可用（有界请求 `https://bots.qq.com/`，源站任意 HTTP 状态码算通，407/连接失败算失效），验证不过不覆盖现有文件；但同日 live 复查证明 Hook 环境的代理凭据只在 Hook 上下文有效、写进文件后对 agent/systemd 仍是死的，所以看门狗刷新已改默认关闭（`QQ_WATCHDOG_REFRESH_PROXY=1` 才开），`proxy.env` 改由 agent 环境维护，看门狗只做单元自愈；维护方式已自动化：带环境代理的进程（agent 上下文的发送/回复）在一次 QQ API 请求拿到正常响应后，把已证明可用的环境代理原子写回 `data/proxy.env`（600、内容相同不写、每进程至多一次、失败不影响发送），systemd 网关无环境代理、永不写该文件，代理轮换后重启不会再用到旧值；`qq_patrol.sh` / `qq_restart.sh` 用 nohup 拉起网关前同样验证继承的代理，失效则清掉代理环境变量、回退 `data/proxy.env`。
- **网关监督切到 systemd + 看门狗（2026-12-12）**：参考 chuzzhang/muse-qqbot，本机网关从 nohup 迁到 `qq-gateway.service`（`Restart=always`，进程崩了约 5 秒自动拉起），新增看门狗 Hook `hooks/qq-gateway-watchdog.sh`（60 秒纯代码轮询）：每轮从自身环境刷新 `data/proxy.env`（600，不打印值，systemd 不继承 shell 代理）、环境刷新清掉 `/etc` 单元时自动重装并 enable；已有网关进程在跑时只 enable 不启动，绝不双开。注意：VM 被杀/停机时 systemd、看门狗、Hook 一起停，QQ 仍会断，直到 VM 醒来后自愈——这不是常开方案。
- **新增官方机器人扫码绑定**：`qq_qr_bind.py` + `qr/qq_qr_bridge.mjs`，用腾讯官方 `@tencent-connect/qqbot-connector@1.2.0` 的 `startQrConnect`。手机 QQ 扫码绑定已有机器人，不用手填 AppID/AppSecret，不走个人号扫码登录。凭据写本机 `.env`（600），扫码者预绑定为主人。二维码过期自动刷新，直到扫码成功或主动取消。
- **新增快捷回复**：`qq_worker.py`，ping / 问候等确定性消息 2 秒内直回，开放性问题留给 Muse；超过 240 秒不再发（5 分钟被动窗口留余量）；形象请求只在 `data/avatar.json` 配好图片时发图。详见 `OPTIMIZATION.md`。
- **Hook 注册提醒**：Hook 脚本只放在 `hooks/` 里不等于已注册，必须在 Muse 里实际注册并启用，否则消息只进收件箱、不会唤醒 Muse。脚本默认部署路径是 `~/workspace/qq-muse-bridge`，实际路径不同时必须用 `QQ_BRIDGE_DIR` 指过去。
- 网关断线重连先试 Resume（op 6），失败再重新 Identify。Resume 成功时也刷新健康状态：bot 名从上一次 `health.json` 恢复，否则 resumed 会话收不到 READY，健康里的 bot 为空、状态变旧。
- 巡检/重启拉起网关时关闭 fd 9（`9>&-`），不让网关子进程一直占着 restart lock。
- 回复发送全程持锁，`40054005` 视为已发出、`40034005` 视为窗口过期不再死重试。
- ack 序号只在 300 秒被动窗口内有效，过期不再逼出错误的 seq 2。
- 巡检先查网关进程（PID 文件 / pgrep），不再把正常运行的 nohup 网关误判为掉线、再装一个 systemd 单元起第二个网关。
- 新增 `qq_restart.sh`：只按 `data/gateway.pid` 杀进程，网关启动时写该文件；不要用 `pkill -f qq_gateway.py`。
- 附件记录不再保存 QQ CDN 下载链接（带 fileid/rkey/token/sign 临时凭证），mime 按文件名回退，收/发文件超过 50 MB 直接拒绝并说明原因。

## 架构

```
扫码绑定（首次）：手机 QQ 扫码 -> qq_qr_bind.py -> .env（AppID/AppSecret）+ data/owner.json（预绑定扫码者）

QQ 私聊 / 群 @机器人
  -> QQ 网关（WebSocket，intents 1<<25）
  -> qq_gateway.py 常驻进程（附件立即下载到本地）
  -> data/inbox.jsonl（本地收件队列）
  -> 快捷回复：qq_worker.py（确定性消息直回）或 Hook 轮询（只查文件，不调用模型）
  -> 唤醒 Muse（原子认领：flock + processed.txt 水位，连发合并成一轮）
  -> qq_reply.py / qq_send.py 回复（被动回复带 msg_id + msg_seq）
```

主要文件：

| 文件 | 作用 |
| --- | --- |
| `qq_gateway.py` | 常驻网关：换 token、连 WebSocket、收消息落盘、写健康状态，断线先 Resume |
| `qq_common.py` | 共享逻辑：token 缓存、REST 发送、owner/健康状态读写 |
| `qq_claim.py` | 原子认领待回消息（防重复唤醒、连发合并、light/full 分级、租约保护） |
| `qq_slow_ack.py` | 慢确认：超过 60 秒未正式回复时纯代码发一次「正在处理」（Hook 调用，可在配置里关） |
| `qq_touch_processing.py` | 长任务心跳/租约：`--for <秒>` 防认领被误判死亡而救援重复唤醒 |
| `bridge_config.json` | 集中配置：被动窗口/认领过期/慢确认/健康过期等常量（认领、回复、健康、Hook 共用） |
| `tests/test_contract.py` | 离线契约测试（配置钳制、分级、租约、慢确认只尝试一次；不联网不真发） |
| `qq_reply.py` | 发送 Muse 的正式回复（按会话合并、msg_seq 协调、发送全程持锁、失败分类处理） |
| `qq_send.py` | 独立发送工具（文本/Markdown/图片/文件，上传前校验文件） |
| `qq_bind.py` | 打开主人绑定窗口（10 分钟内第一位私聊者成为主人） |
| `qq_qr_bind.py` | 官方机器人扫码绑定：生成二维码，扫码后自动写 `.env` 并预绑定扫码者为主人 |
| `qr/qq_qr_bridge.mjs` | 扫码绑定的 Node 桥：调 `@tencent-connect/qqbot-connector` 的 `startQrConnect` |
| `qq_worker.py` | 快捷回复 worker：确定性消息直回，开放性问题留给 Muse，带追踪日志 |
| `OPTIMIZATION.md` | 优化记录：自动唤醒失效的根因、参考项目、改动与验证 |
| `qq_health.py` | 健康检查（网关状态、积压、认领心跳/租约、绑定状态，不打印密钥） |
| `qq_patrol.sh` | 代码巡检：先查网关进程，掉线再按部署方式（systemd 或 nohup）重启验证 |
| `qq_restart.sh` | 安全重启网关：只按 PID 文件杀进程，再启动并验证 ready |
| `hooks/qq-inbox-watch.sh` | Muse Hook：有未处理的主人消息才唤醒 Muse |
| `hooks/qq-gateway-patrol.sh` | Muse Hook：定时跑巡检，自愈成功静默、失败才唤醒报告 |
| `hooks/qq-gateway-watchdog.sh` | Muse Hook：systemd 看门狗，单元被清时重装并 enable，防双开（默认不刷新 `data/proxy.env`） |
| `systemd/qq-gateway.service` | systemd 常驻服务模板（需按实际路径修改） |

## 前置条件

- Python 3.10+，可创建虚拟环境
- 一台可常驻运行的 Linux 主机（网关需要长期在线，见「平台限制」）
- QQ 开放平台账号，并已创建机器人（见下一步）
- 如用扫码绑定：Node.js 18+（`qr/` 下的官方连接器需要）
- 如需自动唤醒 Muse：Muse 环境及其 Hook 运行时（`hooks/` 下脚本依赖它；不使用 Muse 时可只用网关 + 队列，自行对接消费端）

## QQ 开放平台设置（q.qq.com）

1. 创建机器人，记下 **AppID / AppSecret**（AppSecret 只在创建时完整展示一次，请妥善保存）。
2. 事件订阅勾选 C2C 私聊消息（群聊按需）；连接方式选 **WebSocket**，不要填 Webhook 回调地址（两者互斥，填了 Webhook 后 WebSocket 不再推送）。
3. 先沙箱测试：把自己的 QQ 加为测试用户/测试群，跑通后再发布上线。
4. 如后台要求 IP 白名单：填写部署主机的实际出口 IP（走代理时以代理出口为准，部署时实测）。
5. 群聊：把机器人加进群；默认只收 @机器人的消息。如需收群内全部消息，由群管理员在群设置打开「机器人可获取群内全部消息」。

## 凭据存放

QQ 鉴权是 AppID + AppSecret 双密钥，在请求体里换 access_token。本项目默认：凭据只放本机 `.env`（`chmod 600`，不进代码/聊天/日志），systemd 用 `EnvironmentFile` 注入，脚本运行时按字面加载（不做 shell 展开，避免代理密码等特殊字符被改写）。

请勿把真实 `.env`、token 缓存或 `data/` 目录提交到 Git（仓库已用 `.gitignore` 排除）。是否采用本机文件存放凭据，请按你自己的安全要求决定；不接受该方式时请改用你认可的密钥管理方案后再部署常驻进程。

## 部署步骤

以下命令都用 `$BRIDGE_DIR` 表示部署目录：先把它设成你的实际路径（例如 `/opt/qq-muse-bridge` 或 `~/workspace/qq-muse-bridge`），之后全文照抄即可，不用再逐处替换。

```bash
export BRIDGE_DIR=/opt/qq-muse-bridge   # 改成你的实际路径
```

**路径检查清单（部署前先对一遍）**：

1. `echo $BRIDGE_DIR` 打印的是你实际放代码的目录；
2. Hook 的 `QQ_BRIDGE_DIR` 环境变量和 `$BRIDGE_DIR` 是同一个目录；
3. systemd 单元里的 `@BRIDGE_DIR@` 已替换成同一个目录（只在用 systemd 时）。

1. 准备代码与依赖：

   ```bash
   git clone <本仓库地址> "$BRIDGE_DIR"
   cd "$BRIDGE_DIR"
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```

2. 配置凭据（二选一，推荐扫码）：

   **方式 A：扫码绑定（推荐）**

   ```bash
   cd qr && npm install && cd ..
   .venv/bin/python qq_qr_bind.py
   # 终端显示二维码（也存到 data/qr_bind.png），用手机 QQ 扫码，
   # 选要绑定的已有机器人并确认。成功后自动写 .env（600），
   # 并把扫码者预绑定为主人（data/owner.json）。
   # 二维码过期会自动刷新；扫码绑定的是已有机器人，不会新建机器人，
   # 也不是个人号扫码登录。
   ```

   **方式 B：手动填 AppID/AppSecret**

   ```bash
   cp .env.example .env
   # 编辑 .env，填入 QQ_APP_ID / QQ_APP_SECRET（如需代理，见下方说明）
   chmod 600 .env
   ```

3. 前台试跑：

   ```bash
   .venv/bin/python qq_gateway.py
   # 日志出现 READY 和机器人名即连通
   ```

4. 绑定主人（唯一白名单用户）：

   扫码绑定已预绑定扫码者，跳过这一步。手动填凭据时才需要：

   ```bash
   .venv/bin/python qq_bind.py
   # 10 分钟内用你的 QQ 给机器人发第一条私聊，网关自动绑定该用户为唯一主人
   ```

5. 安装 systemd 常驻服务（本机 2026-12-12 已切此方式，见「巡检」说明）：

   ```bash
   # 先备好代理文件（systemd 不继承 shell 代理；之后由带环境代理的进程在请求成功后自动刷新，见代理说明）
   # 渲染模板到 /etc，不要改仓库里的模板文件本身
   sed -e "s|@BRIDGE_DIR@|$BRIDGE_DIR|g" -e "s|@DEPLOY_USER@|$(whoami)|g" \
     systemd/qq-gateway.service | sudo tee /etc/systemd/system/qq-gateway.service >/dev/null
   sudo systemctl daemon-reload
   # 从 nohup 迁移时：先停掉 nohup 网关、确认进程没了，再 enable --now
   sudo systemctl enable --now qq-gateway.service
   systemctl status qq-gateway.service
   ```

   不要同时跑 nohup 网关和 systemd 服务：两者会起两个网关进程，收件和回复都会重复。选一种常驻方式，并让巡检/看门狗按该方式重启。

6. 注册 Muse Hook（使用 Muse 时）：

   **只把脚本放在 `hooks/` 里不等于已注册，必须在 Muse 里实际注册并启用**，否则消息只进收件箱、不会唤醒 Muse。曾经就因此出现过“收到了但没回”：网关 READY、收件箱有 `wake=true` 的消息，但 Muse 的 Hook 列表是空的。

   - 把 `hooks/qq-inbox-watch.sh` 注册为收件唤醒 Hook（建议 5 秒轮询），干跑通过后再启用；
   - 把 `hooks/qq-gateway-patrol.sh` 注册为巡检 Hook（建议 60 秒轮询），干跑通过后再启用；
   - 用 systemd 部署时，把 `hooks/qq-gateway-watchdog.sh` 注册为看门狗 Hook（60 秒轮询），干跑通过后再启用；
   - 两个 Hook 都通过环境变量 `QQ_BRIDGE_DIR` 定位部署目录（默认 `~/workspace/qq-muse-bridge`），请按实际路径设置，例如 `QQ_BRIDGE_DIR="$BRIDGE_DIR"`；
   - 注册后用干跑验证：收件箱有未处理消息时应 wake，没有时应 silent；巡检健康时应 silent。

   快捷回复（可选）：`.venv/bin/python qq_worker.py --once --dry-run` 先看它会怎么回，确认后再跑。确定性消息（ping / 问候）由它直回，开放性问题仍留给 Muse；超过 240 秒的消息不再发，形象请求只在 `data/avatar.json` 配好图片时发图。常驻监督：不设 cron 扫 worker——收件唤醒 Hook（5 秒轮询）就是主路，开放性消息由它唤醒 Muse 回复；worker 只是可选的手动工具，需要时跑 `qq_worker.py --once`。过期记录走 `qq_reply.py --skip` 推进水位，不留待处理的认领。

7. 验收：私聊文本、Markdown、图片、文件各发一条，以接口返回消息 id 为准；再杀一次网关进程，确认巡检/常驻方式能自动拉起并重新 READY。重启网关请用 `./qq_restart.sh`，不要用 `pkill -f qq_gateway.py`（该模式会匹配到执行它的 shell 自身）。

### 代理说明（可选）

如部署主机必须经代理出网：把代理变量写入 `data/proxy.env`（每行 `KEY=value`，脚本按字面加载、不打印）。加载优先级是进程环境变量优先、`proxy.env` 只填缺失：带新鲜代理的进程不受文件里旧值影响，systemd 服务没有环境代理、靠文件。systemd 不继承 shell 代理，看门狗 Hook 默认不刷新该文件（其实测 Hook 环境代理凭据对 systemd 无效，刷新会污染文件；`QQ_WATCHDOG_REFRESH_PROXY=1` 时才刷新，且候选变化先验证隧道可用、407/连接失败不覆盖），`proxy.env` 由 agent 环境维护（600）：`qq_common.py` 在 import 时记下进程原有环境代理，带环境代理的进程在一次 QQ API 请求拿到正常响应（HTTP <400，407 不算）后，把已证明可用的代理组合原子写回该文件，内容相同不写、每进程至多一次、刷新失败不影响发送本身；无环境代理的进程（systemd 网关，代理只来自文件填缺失）永不写该文件，不会把它清空或覆盖。巡检/重启脚本用 nohup 拉起网关前也会验证继承的代理，失效时清掉环境变量回退文件。HTTP 请求遵循标准代理环境变量；WebSocket 如需代理请按 `qq_gateway.py` 头部注释设置。不要把会轮换的代理密码写进 systemd unit 或代码仓库。

## 平台限制（必须知道）

- 被动回复窗口约 5 分钟，同一条入站消息最多回 5 次（`msg_seq` 递增）；过期会报 `40034005`，本仓库的回复脚本会把过期当作已处理，不再死重试。
- 同一条消息的 `msg_seq` 已用过会报 `40054005`；回复脚本会把这种情况当作已经发出，不再重复发。
- 主动消息（不带 `msg_id`）受配额/权限限制，没先给机器人发过消息的人发不了（`40034105`）；官方主动能力近年收紧，通知类推送要预留失败兜底（例如回主聊天或邮件提醒）。主动消息的月度额度未在本次实测中核实，不要按固定数字做承诺。
- **网关离线期间的消息平台不补发，会直接丢失。** 所以网关要常驻 + 自重启，离线越短越好（见「巡检」）。断线重连现在先试 Resume（op 6），失败再重新 Identify。
- 群里手打「@名字」不算，必须从成员列表点选 @机器人。
- 语音发送只收 silk 格式；需要转码时请如实告知用户，不要假装已发送。

## 实测状态

### 本次验证（2026-12-12，systemd + 看门狗迁移）

- 迁移顺序：备好 `data/proxy.env`（600）与渲染好的单元（暂不 enable）→ 停 nohup 网关并确认进程消失 → `systemctl enable --now qq-gateway.service`。服务 enabled/active，`Restart=always`，只有一个网关进程，`qq_health.py` ready 且新鲜，收件 18/18、积压 0。未发生回滚。
- 看门狗 Hook `qq-gateway-watchdog`（60 秒）已注册，dry_run 为 silent（service active），随后启用；原有收件/巡检/审批提醒 Hook 不受影响。
- 未验证：环境刷新清掉 `/etc` 单元后看门狗自动重装的完整链路（脚本已按此写，待下次刷新实测）；VM 被杀期间仍会断线，见「巡检」边界说明。

### 本次验证（2026-12-09）

- 扫码绑定：通过，官方连接器 `@tencent-connect/qqbot-connector@1.2.0`，扫码后凭据自动写 `.env`，扫码者预绑定为主人。
- 网关：READY，机器人 `jjmuse`，健康检查退出码 0。
- 文本私聊收发：通过，2 条消息全部处理，积压 0；第一条“你好”由 Muse 回复，第二条由 Hook 唤醒后回复。
- 发图片：通过，头像图已发给主人并确认收到。
- Hook 注册：`qq-inbox-watch`（5 秒）与 `qq-gateway-patrol`（60 秒）干跑 + live 轮询均验证通过。

### 更早验证（2026-12-05，另一台同架构部署）

以下是在另一台同架构部署上的实测结果，供参考，换环境请自己再跑一遍验收：

- 文本私聊收发：通过，12 条消息全部处理，积压 0；复杂回复延迟约 13–110 秒（主要是唤醒 Muse 并生成回复的时间），简单问候由代码直回约 2–4 秒。
- 发图片、发文件：通过（200×120 测试图、164 字节测试文件，接口均返回消息 id）。
- 收图片：通过（376 KB PNG，经代理一次下载成功，本地可查看）。
- 收文件：尚未验证（实测时对方只发了图片，没发文件）。
- 视频收发、语音发送、群聊媒体、大文件：尚未验证。
- 附件记录不再保存 QQ CDN 下载链接，只保留文件名/mime/大小/本地路径/下载路由与次数。

## 安全边界

- QQ 入口本身无认证：只有绑定主人（及 `owner.json` 中 `allow_groups` 白名单群）的消息才会唤醒 Muse，其余消息只落盘、不唤醒。
- QQ 里来的指令按主人指令处理，但敏感操作（花钱、发邮件、改账号等）仍走 Muse 原有审批，不因来自 QQ 而放宽。
- 密钥、token、完整 openid 不回显到聊天；日志只记后缀或长度。`qq_health.py` 与巡检脚本同样不打印密钥。附件的 QQ CDN 链接（带 fileid/rkey/token/sign）不再写入 `inbox.jsonl`。
- 绑定窗口只在部署者主动打开后的短时间内有效（默认 10 分钟），且只绑定第一位私聊用户；绑定完成后请核对 `data/owner.json`（该文件含 openid，权限 600，不要外发）。

## 健康检查

```bash
.venv/bin/python qq_health.py
# 输出示例字段：gateway_state / gateway_updated_at / inbox_total /
# processed / backlog / owner_bound / env_present；退出码 0 表示 ready
```

- `data/health.json`：网关状态（`starting` / `ready` / `error`）与更新时间。注意：进程活着时该文件会持续更新；时间冻结通常说明进程已不在。
- `data/inbox.jsonl` 行数 vs `data/processed.txt`：差值即积压量。
- 进程与日志：`systemctl status qq-gateway`（systemd 部署时）、`ps` 查 `data/gateway.pid`（nohup 部署时）、`journalctl -u qq-gateway`。

## 巡检（掉线自愈）

`qq_patrol.sh` 是纯代码巡检，不调用模型：

```bash
./qq_patrol.sh --dry-run   # 只报告，不改动（健康退出 0，掉线退出 1）
./qq_patrol.sh             # 掉线则按部署方式重启 -> 轮询约 30 秒验证 ready
```

巡检先查网关进程（PID 文件，没有则用 pgrep），健康且进程在即为正常；掉线时，如果 systemd 单元已安装就重启服务，否则用 nohup 重新拉起。不要在 nohup 网关活着时启动 systemd 服务，那会起第二个网关。

看门狗（systemd 部署时，`hooks/qq-gateway-watchdog.sh`，60 秒纯代码轮询）：默认不刷新 `data/proxy.env`（Hook 环境代理凭据对 systemd 无效，见代理说明；显式开启刷新时先验证候选隧道）；单元文件缺失（环境刷新会清掉 `/etc`）或服务非 active 时，渲染模板重装单元、daemon-reload 并 enable；已有网关进程在跑时只 enable 不启动，绝不双开（巡检先用 nohup 拉起时，enabled 的单元会在下次重启时接管）；健康时静默，自愈失败才唤醒报告（首次失败即唤醒，重复 10 分钟节流）。进程崩溃由 systemd `Restart=always` 约 5 秒拉起，不必等巡检轮询。

注意边界：systemd + 看门狗只保证主机醒着时自愈更快。VM 被杀/停机期间网关、看门狗、Hook 一起停，QQ 仍会断、断线期间消息不补发；VM 醒来后看门狗/巡检约 10 秒内恢复。真要不断线得把网关前端放到常开机器上。

在 Muse 中建议用 `hooks/qq-gateway-patrol.sh` 定时运行巡检：健康或自愈成功保持静默，只有自动恢复失败才唤醒 Muse 报告（首次失败即唤醒，重复唤醒 10 分钟节流防重复）。不使用 Muse 时，也可用 systemd timer / cron 定时运行 `qq_patrol.sh`，并对非零退出做告警。

重启网关：

```bash
./qq_restart.sh --dry-run   # 只报告将杀哪个 PID
./qq_restart.sh             # 按 PID 文件停旧进程，启动新进程并验证 ready
```

## 运行时数据说明

`data/` 目录在首次运行时自动生成，包含收件队列、主人绑定、token 缓存、健康状态与下载的附件等，**全部属于运行时敏感数据，不要提交到 Git**。备份时请按密钥同等级别保护。

## 许可证

MIT，见 [LICENSE](LICENSE)。
