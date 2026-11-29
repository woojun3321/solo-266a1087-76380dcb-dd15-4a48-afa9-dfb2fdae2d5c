# git-merge-queue

用 FastAPI 给本地 Git 仓库实现的 CI 合并队列（merge queue）。开发者提交本地分支的
commit SHA 入队，服务为每个队列项计算**候选提交**（candidate），CI 轮询待测项、对候选
SHA 跑测试并回报结果，服务只在安全时推进主分支。

## 核心语义

- **候选累积**：第 N 个队列项的候选 = `merge(第 N-1 项的候选, 第 N 项的 SHA)`，队首的
  基线是当前主分支。候选通过 `git merge-tree --write-tree` + `git commit-tree` 计算，
  不碰工作区，并发布到 `refs/merge-queue/<id>` 方便 CI 拉取。
- **并行送测**：`GET /ci/jobs` 一次返回所有待测项；前项没测完，后项也可以先送测、先回报。
- **晋升规则**：队首候选测试通过**且**它的直接基线仍是当前主分支时，主分支通过
  `update-ref`（带 CAS）推进到该候选。晋升后下一项的基线恰好就是新主分支——基线未变，
  它之前的通过记录直接沿用，可以在一次回报里链式晋升多项。
- **失败/冲突**：队首（或任意项）测试失败、或重建时发现合并冲突 → 主分支保持不动，
  该项移出队列，其后的所有候选依次重建。
- **重建即作废**：重建后的候选是新提交，状态重置为 `queued`——旧候选上的通过记录不会
  带过来；针对旧候选 SHA 的迟到回报会被识别为 `stale candidate` 并忽略。
- **晋升凭据**：每次队列把主分支推进到某候选时，在同一次 `update-ref` 事务里写入
  `refs/merge-queue-promoted/<新主分支 SHA>`（内容含队列项编号与原始分支提交 SHA）。
  主分支推进与凭据写入是原子的：凭据写失败则主分支不推进（候选保持已通过，CI 可重送
  通过结果重试）；CAS 失败（主分支在竞争中被外部移动，哪怕被指到同一个候选）则整笔事务
  被拒，绝不留下凭据。凭据存在仓库 refs 里，重启后依然可查，供发布审计使用。
- **发布审计**：`POST /releases/commits` 传入两次发布的完整提交 SHA，沿主分支第一父链
  列出旧 SHA 之后、截至新 SHA 的提交（从旧到新），并标注哪些是队列推进的、对应哪个
  队列项与原始分支提交。查询以开始时刻读到的主分支为准；两个 SHA 必须都在这条第一父链
  上，且旧 SHA 不得晚于新 SHA，否则拒绝。

## 快速开始（docker compose）

```bash
docker compose up -d --build
./scripts/demo.sh          # 完整演示：入队 → CI 送测 → 乱序回报 → 链式晋升 → 发布审计
```

默认会用 `seed` 一次性容器在命名卷里初始化一个演示仓库（含 `feature/multiply`、
`feature/greet` 两个分支）。要管理真实仓库，把 compose 里的卷改成绑定挂载：

```yaml
services:
  merge-queue:
    volumes:
      - /path/to/your/repo:/repo
```

（此时可删掉 `seed` 服务；裸仓库和非裸仓库都支持。）

## 本地开发

```bash
pip install -r requirements-dev.txt
python -m pytest                              # 28 个端到端测试
REPO_PATH=/path/to/repo MAIN_BRANCH=main \
  uvicorn app.main:app --reload --port 8000
```

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/queue` | 开发者提交 `{"sha": "<commit>"}` 入队；返回 `{id, candidate, base, ...}`。合并冲突 → `409`（附冲突文件列表），已合入/重复 → `409`，未知提交 → `404` |
| `GET` | `/ci/jobs` | CI 轮询：所有待测项及其候选 SHA（顺序无关，均可送测） |
| `POST` | `/ci/report` | CI 按两者回报：`{"item_id", "candidate", "success", "detail?"}`。`applied:false` 表示未知项或过期候选（迟到回报），可安全重试 |
| `GET` | `/queue` | 当前主分支、队列项（含位置/状态/代数）与最近历史 |
| `DELETE` | `/queue/{id}` | 取消队列项，后续候选自动重建 |
| `POST` | `/admin/rebuild` | 主分支被外部推送移动后，把整个队列重建到当前主分支上 |
| `POST` | `/releases/commits` | 发布审计：`{"old_sha", "new_sha"}`（也接受 `from/to`、`from_sha/to_sha`）。返回两次发布之间主分支第一父链上的提交（旧→新），队列推进的提交附 `credential: {item_id, commit_sha}`，其余为 `null`。条件不满足 → `400`，未知提交 → `404` |
| `GET` | `/releases/commits?old_sha=&new_sha=` | 同上，查询串形式 |
| `GET` | `/healthz` | 健康检查 |

### 典型流程

```bash
# 1. 开发者提交分支 HEAD 的 SHA
curl -X POST localhost:8000/queue -H 'content-type: application/json' \
     -d "{\"sha\": \"$(git rev-parse feature/x)\"}"
# => {"id": 1, "candidate": "cafe…", "base": "<main>", "status": "queued"}

# 2. CI 轮询待测项
curl localhost:8000/ci/jobs
# => {"jobs": [{"id": 1, "candidate": "cafe…", …}]}

# 3. CI 对候选 SHA 跑测试（git fetch origin cafe… 或直接读 refs/merge-queue/1），
#    然后按 (item_id, candidate) 回报
curl -X POST localhost:8000/ci/report -H 'content-type: application/json' \
     -d '{"item_id": 1, "candidate": "cafe…", "success": true}'
# => {"applied": true, "promoted": [1], "main": "cafe…"}
```

## 配置（环境变量）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `REPO_PATH` | `.`（compose 中为 `/repo`） | 目标 git 仓库路径 |
| `MAIN_BRANCH` | `main` | 被推进的主分支 |
| `STATE_PATH` | 自动：`<git-dir>/merge-queue-state.json` | 队列持久化文件；设为 `off`（或空字符串）禁用 |
| `STARTUP_WAIT_SECONDS` | `30` | 启动时等待仓库/分支就绪的秒数（配合 seed 容器） |

## 设计说明

- **并发**：所有状态变更都在单个 `asyncio.Lock` 内串行执行；git 调用走
  `asyncio` 子进程，不阻塞事件循环。主分支推进用 `git update-ref <new> <old>`
  做 compare-and-swap，与外部推送竞争时安全失败。
- **确定性候选**：候选提交的作者/提交时间固定为入队时刻，message 只含队列项 id
  与源 SHA——队列未变时重启服务会重建出**相同**的候选 SHA，CI 在途测试不会白费。
- **持久化**：活跃队列（id、SHA、代数、入队时间）写入 `STATE_PATH`，重启后重建
  候选；所有项回到 `queued`，通过记录绝不跨越重建生效。晋升凭据不依赖
  `STATE_PATH`，总是保存在仓库的 `refs/merge-queue-promoted/` 下。
- **主分支被外部移动**：晋升条件（队首基线 == 当前 main）会自动阻止不合规的推进；
  调用 `POST /admin/rebuild` 重新对齐，冲突项按规则移出。

## 项目结构

```
app/
  main.py    # FastAPI 路由
  queue.py   # 合并队列状态机（候选计算、晋升、失败重建）
  gitops.py  # git 子进程封装（merge-tree / commit-tree / update-ref）
  models.py  # 请求模型
tests/       # 端到端测试（pytest + TestClient + 临时 git 仓库）
scripts/     # seed-repo.sh（compose 演示仓库初始化）、demo.sh（全流程演示）
```
