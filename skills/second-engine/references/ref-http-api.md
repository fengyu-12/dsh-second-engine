# HTTP 兜底与路由（手拼 curl 都收在这里）

> **触发**：会话没有 `second_engine_*` 工具（旧宿主 / tools 服务缺失）、要改引擎全局配置、查全量路由、或排障。
> 常规路径一律用原生工具，见 `SKILL.md` §0.4。入口 `$DSH_WEB_URL` 随端口变，**别写死**。
> 超时 ≠ 未创建，**不自动重试**。

## 1. 状态 / 切引擎 / 派单

```bash
W="$DSH_WEB_URL"   # 例: http://127.0.0.1:<Web端口>
curl -s "$W/second-engine/api/status"      # 自检: {"ok":true,...}（常规查状态用 second_engine_status）
curl -s -X POST "$W/second-engine/api/config" -H 'Content-Type: application/json' -d '{"engine":"codex"}'   # 切引擎（回包 engine.active；切档用 {"preset":"…"}）
curl -s -X POST "$W/second-engine/api/task" -H 'Content-Type: application/json' \
     -d '{"prompt":"<自包含工单>","workdir":"<工作目录绝对路径>","ephemeral":true,"engine":"claude"}'   # → {"id":"..."}
```

- 取消：`POST /second-engine/api/task/cancel`（工具有 `second_engine_job_cancel`）
- 复核：`POST /second-engine/api/review`，可带 `files:["相对 workdir 的路径", …]`；续轮 `{content, prev:"<上一轮id>"}`；回辩 `reply:[{issueId,decision,reason}]`
- 列表：`GET /second-engine/api/tasks`、`GET /second-engine/api/reviews?limit=`

## 2. consult 求助查询（无工具等价物）

主 AI 侧没有被动通道 ⇒ **派单前记基线 → 收单后比增量 → 收尾前再查一次**。2026-10-25 起记录支持 `taskId`（派单 prompt 写明「你的工单 id 是 X，consult 时回传」即精确归属）；不带时增量法是唯一可靠判据：

```bash
BASE=$(curl -s "$W/second-engine/api/consults" | python3 -c "import sys,json;print(json.load(sys.stdin)['count'])")
# …派单、收单…
curl -s "$W/second-engine/api/consults"   # count 超出 BASE 的部分 = 本次新增求助
```

## 3. 排障字段

- `GET /second-engine/api/task?id=<id>`：`liveBytes` / `tokens` / `stuckSuspect`（看门狗 300s 无输出置位）/ `output` / `outputTruncated`
- `GET /second-engine/api/tasks`：全量任务；`notifyUndelivered:true` = App 通知没发出去
- 过程流 `.live` 出现补丁回显（`Success. Updated the following files: M xxx`）才算在动，`liveBytes` 涨不代表干活

## 4. 全量路由清单

`curl -s "$W/second-engine/api/_meta"`（method / path / desc 随代码自动生成，**勿手抄**）；浏览器桥的 4 条 `/api/bridge/*` 另注册于 `bridge-routes.js`，不在此清单。

## 5. 设备桥端口别混

App 设备桥（`/app/*` 读屏/点按/截屏/通知）不是插件路由，未知路径会被当 shell 命令回 `{"result":"[NO_CMD]"}` —— 是敲错门，不是插件故障（2026-09-27 实测踩过）。
