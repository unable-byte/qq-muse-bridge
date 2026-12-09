# 全部优化清单（2026-12-09，四路通读后汇总）

来源：网关、收件/认领/回复、扫码绑定/安全、Hook/部署/文档四份审查。
原则：只改代码和文档，不动 QQ，不发消息，不打印密钥，不改 main 分支（本地改完先验证，再由用户决定推）。

## A. 收件 / 认领 / 回复（最危险，先做）
- A1 qq_worker.py：先 peek 再认领。只有快路径/图片可回的消息才调 qq_claim.py；open-ended 一律不认领，或认领后立即释放 pending（不推进水位）。
- A2 qq_worker.py + qq_reply.py：混合 burst 不丢消息。若一次认领里有任何 needs_agent，worker 本轮什么都不回，整单留给 Muse；或给 qq_reply.py 加按会话/按记录推进水位的能力。
- A3 qq_reply.py:91,103、qq_worker.py:116,135、qq_claim.py:41：捕获 subprocess.TimeoutExpired，返回结构化 failed，不抛 traceback；claim 用 LOCK_NB + 短重试，不无限阻塞。
- A4 qq_reply.py：发前按 received_epoch 算 age，过期会话直接标记 expired 不调 _send_once；子进程超时取 min(60, 剩余窗口秒数)。
- A5 qq_send.py:86-92,95-96：多媒体并存时明确报错不静默丢；失败只打 code/message，不打原始返回体；上传失败不重复上传。
- A6 qq_worker.py:126-135：图片分支先写文案，用 per-claim 唯一临时文件（tempfile.NamedTemporaryFile），发完删除；不共用 /tmp/qq_reply.txt。
- A7 qq_health.py：输出 gateway_age_secs、oldest_unprocessed_age_secs、pending_age_secs；updated_at 超过约 60 秒判不 ready；积压最老超过 240 秒单独标记。
- A8 qq_worker.py:70-80：快路径归一化（去尾部 。！？!?、去空格、lower），补常见变体（你好呀、在吗？、ping! 等）；状态回复的机器人名从 data/health.json 读，不硬编码 jjmuse。

## B. 网关可靠性
- B1 qq_gateway.py:327、qq_common.py:279-286、qq_patrol.sh、qq_restart.sh：每次心跳和每次分发都写 health，带 last_seq、last_dispatch_at；巡检/重启要求 updated_at 新鲜（约 2 倍心跳间隔），否则判掉线。
- B2 qq_gateway.py:346-365：clean return 也退避。记录 session_start，uptime < 10 秒时按当前 backoff 睡眠再重试（2 秒翻倍到 60 秒），只有活过 60 秒的会话才重置 backoff。
- B3 qq_gateway.py:331,244-249,131：事件走单一 asyncio.Queue 按到达/seq 顺序处理；bounded seen-set（最近 1000 个 msg_id，TTL 300 秒），重复先跳过；附件文件名加 msg_id 或 UUID，不只用 int(time.time())。
- B4 qq_gateway.py:284-285,315：connect 用 open_timeout=15，Hello 用 asyncio.wait_for 15 秒；加 watchdog，约 2 倍心跳间隔无帧且无心跳成功就断开重连。
- B5 qq_gateway.py:305-311：心跳 except 记日志，设共享 asyncio.Event，接收循环看到就断开触发 Resume；或每轮检查 hb.done()。
- B6 qq_common.py:122-133,157-184,199-208,230-241：_http_json 用一个 requests.Session；api_get/api_post 对 429/5xx 最多重试 3 次，指数退避，尊重 Retry-After；get_access_token 刷新前对 token 缓存文件 flock；get_gateway_url 保留原始错误。
- B7 qq_gateway.py:139-149：附件下载去掉重复的 proxy 尝试（proxy 一次再 direct），跨尝试复用一个 Session。
- B8 qq_patrol.sh:98-104、qq_restart.sh:57-65、qq_patrol.sh:76-81：重启前先把 health 写成 starting 并记 restarted_at，验证要求 updated_at > restarted_at；kill/start 段用 flock data/restart.lock；PID 用 /proc/<pid>/cmdline 含 qq_gateway.py 校验；patrol 也加等 10 秒再 kill -9 的循环。

## C. 扫码绑定 / 安全
- C1 qq_qr_bind.py:118-123,298-305,310-318,127-136、qq_common.py:146-155：所有凭据文件先 chmod 600 再 replace（或 os.open 带 0o600 创建）；qr_bind.json 也改成 tmp+replace；token 缓存同理。
- C2 qq_qr_bind.py:181-238,287-333、qr/qq_qr_bridge.mjs:33,36-42：加总超时（默认 10 分钟，与 qq_bind.py 一致，或 --timeout 参数），超时/退出时杀子进程组；显式捕获 subprocess.TimeoutExpired；父进程退出时子进程也终止。
- C3 qq_qr_bind.py:296-322、qq_common.py:158-166：成功换绑后删除 data/token_cache.json；或在缓存里记 AppID，AppID 不符当缓存未命中。
- C4 qq_qr_bind.py:322,290-294：二维码图片在所有退出路径（成功、过期、失败、SIGINT/SIGTERM）都删除，try/finally 处理。
- C5 qq_qr_bind.py:309-326：userOpenid 为空时不只报 bound，报 bound_no_owner 并提示跑 qq_bind.py；已有不同 owner 的 owner.json 不静默覆盖，需 --force。
- C6 qq_qr_bind.py:145-150,167-172、requirements.txt：_ensure_connector 校验已装包的版本和 lockfile 完整性，不符重装；有 lockfile 时用 npm ci --ignore-scripts；Python 依赖加上下界（websockets>=12,<13 等），fallback pip 安装用 requirements.txt 同一规格。
- C7 qq_qr_bind.py:290-294,333,73-86,92-115：RuntimeError 也按 --attempts 重试并短退避；每条路径都记 last_error；_load_env_file/_write_env 读失败时大声失败，不当空文件处理，不静默丢其他 .env 行。
- C8 qq_qr_bind.py:103-115,295,61：.env 解析用正则容忍 export 和空格，替换后断言每键唯一；写前校验 appId/appSecret 非空与格式；尊重 QQ_ENV_FILE（或从 .env.example 删掉它）。

## D. Hook / 部署 / 文档
- D1 hooks/qq-inbox-watch.sh:7,11、hooks/qq-gateway-patrol.sh:8,12：仓库里两份脚本的默认路径改成 ${HOME}/workspace/qq-muse-bridge；或从脚本位置推导，data/inbox.jsonl 不存在时大声失败，不 silent "no inbox yet"；加 grep 检查不留 ~/qq-muse-bridge 默认值。
- D2 qq_worker.py:126-134,89、README.md、OPTIMIZATION.md：修图片分支（同 A6）；明确归属：要么用 systemd/cron --once 每 30 秒管起 worker，Hook 只做 fallback；要么删 worker 并删 README 里的说法。expired_window 不留 pending，改走 qq_reply.py 的跳过路径。
- D3 hooks/qq-inbox-watch.sh:45-54：pending 已过期（>=180 秒）或 processed 自上次唤醒没推进时，绕过 60 秒节流；或把节流降到 15-20 秒。
- D4 hooks/qq-gateway-patrol.sh:3-4、qq_patrol.sh:87-95、README：巡检头改成“按已装的监管方式重启（有 systemd 就 systemd，否则 nohup），验证 ready”，不说“重装 unit”。
- D5 systemd/qq-gateway.service:13,16,20,21-22,27：明确本机监管方式。若留 nohup/exec + 巡检，就在文档写明不装 unit；若迁 systemd，加 User=、PIDFile=data/gateway.pid、StartLimitBurst=3/StartLimitIntervalSec=60，路径参数化，安装前先停 exec 网关。
- D6 README.md：部署节顶部引入一个 $BRIDGE_DIR 变量，全文档统一用它；加 3 行路径自查（ls $BRIDGE_DIR/data/inbox.jsonl、echo $QQ_BRIDGE_DIR）。
- D7 PATCH_NOTES.md:32-42,65-70,183,196-202：删掉/归档已失效的后半段，换成已合并记录（PR #1、PR #2、合并 SHA、日期），刷新“没改什么”列表。
- D8 hooks/qq-gateway-patrol.sh:36-44：首次失败就 wake，重复失败再节流到 5-10 分钟；或加 cron fallback，health.json 超 10 分钟没更新就报告。

## 验证（每项做完都要跑）
- python -m py_compile 所有改过的 .py；node --check qr/qq_qr_bridge.mjs；bash -n hooks/*.sh
- qq_worker.py --once --dry-run；qq_health.py；hooks dry-run（qq-inbox-watch、qq-gateway-patrol）
- 不动 QQ，不发消息，不认领真实积压（除非积压为 0 且用 dry-run）
- 更新 OPTIMIZATION.md，记下改了什么、验证结果、还剩什么
- 最后 git status / git diff --stat 核对，不推 main，等用户决定推法
