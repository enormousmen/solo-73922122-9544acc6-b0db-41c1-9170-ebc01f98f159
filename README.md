# 构建筛选 · Build Filter

单仓流水线（monorepo）的镜像构建筛选与预发清单回执服务。选择发布分支、候选分支和浅拉取深度上限后，服务：

1. **记录两端提交**（创建会话时用 `git ls-remote` 固定 SHA）；
2. 只用**限深浅拉取**取得的历史计算合并基准；
3. 合并基准**唯一且可信**时，按「基准 → 候选提交」的目录变化给出镜像构建清单；
4. 基准缺失、不唯一或受浅历史限制无法确认时，**建议全量构建**；
5. 在会话页**提交预发镜像清单的构建回执**（候选提交号 + 各镜像 sha256 摘要），按目录树比对决定缺件镜像能否沿用当前生效摘要，并把候选提交号与全套摘要**原子发布**为生效中的预发清单。

发布分支是产出镜像的一侧，候选分支只用于比较。公共目录（默认 `shared`、`deploy`）有任何变化，全部镜像重建。

## 快速启动（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

首次启动会在数据卷里生成样仓（`/data/sample-repo`）。数据（会话 JSON 与每个会话的裸缓存仓库）保存在命名卷 `build-filter-data`。

```bash
docker compose down          # 停止
docker compose down -v       # 停止并删除数据卷（重新生成样仓）
```

## 本地运行（不使用 Docker）

需要 Python 3.10+ 与 git：

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python wsgi.py               # http://127.0.0.1:5000
```

生产式启动（与容器一致）：

```bash
DATA_DIR=./data gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 8 wsgi:app
```

运行测试：

```bash
pip install -r requirements-dev.txt
python -m pytest tests -q
```

## 页面操作

1. 在首页选择**发布分支**、**候选分支**和**浅拉取深度上限**，创建会话。
2. 会话页点「开始限深拉取」，每步按 `FETCH_STEP` 加深（不超过上限）。
3. 「暂停拉取」后，可在同一页向样仓的发布/候选分支**提交并推进分支**。
4. 「继续拉取」后仍按**创建时记录的提交**计算；页面同时显示当前分支 tip 与「已推进」标记。
5. 基准确认后可看到：两端提交、基准提交、基准→候选的目录变化、构建清单与选择依据。
6. 已到深度上限仍未确认时，点「分析当前状态」得到全量构建建议及原因码。

## 预发镜像清单与构建回执

会话页的「预发镜像清单与构建回执」卡片用于值班员提交构建回执并发布预发清单。

### 回执规则

- **只接收本会话固定候选的回执**：提交号必须等于创建会话时固定的候选 SHA，否则拒绝。
- **首发须填齐**：当前没有生效清单时，回执必须包含全部镜像的 sha256 摘要；缺任一摘要即拒绝，不产生生效版本。
- 此后缺摘要的镜像进入**目录比对中（comparing）**，不改变生效清单；另一笔摘要齐全的回执可以**先行发布**。
- 对「比对中」的回执点「按当前生效版本重判」时，**始终按届时生效的版本**判定：
  - 缺件镜像的**源码目录和每个公共目录**在生效版本提交与候选提交间完全相同（无文件增删、内容 hash 或模式变化）→ 沿用该镜像的当前摘要，补全后发布新版本；
  - 任一相关目录不同 → 回执置为「需补建（blocked）」，列出每个需补建镜像及发生变化的目录，**生效中的清单保持不变**。
- 候选提交号与全套摘要**一起原子生效**，落盘到 `DATA_DIR/active-manifest.json`；同卷重启后网页与 JSON 接口仍可读取。

### 目录树比对口径

比对直接读取样仓 Git 树（`git ls-tree -r -z`），按 `路径 → (模式, blob hash)` 比较：文件新增、删除、内容变化（blob hash 不同）或模式变化（如 `100644`→`100755`）任一发生即判定该目录有改动。每个镜像同时核对它自己的源码目录与全部公共目录。

### JSON 接口

| 接口 | 说明 |
| --- | --- |
| `GET /api/manifest` | 当前生效清单（版本号、候选提交号、全套摘要、待比对回执数量、镜像与公共目录配置） |
| `GET /api/sessions/<id>` | 会话固定提交、阶段、全部回执记录（状态/缺件/重判结果）与当时生效清单 |

## 样仓分支速查

样仓由 `app/sampledata.py` 生成，可用于演示各种结论：

| 发布分支 | 候选分支 | 预期 |
| --- | --- | --- |
| `main` | `feature/api-tweak` | 唯一基准，只构建 `api` |
| `main` | `feature/web-move` | 唯一基准，`api` 与 `web` 都构建（文件跨目录移动） |
| `main` | `feature/deploy` | 公共目录 `deploy/` 变化，全部构建 |
| `main` | `feature/deep` | 低深度时受浅历史限制 → 全量；加大深度后可确认 |
| `criss-a` | `criss-b` | 两个合并基准 → 全量 |
| `main` | `feature/orphan` | 无共同祖先（基准缺失）→ 全量 |

## 设计要点

### 固定提交与暂停语义

- 创建会话时立即解析并保存两端 SHA（`pinned.release` / `pinned.candidate`）。
- 之后每一步 `git fetch --depth=N <url> <sha>` 都使用**这两个固定 SHA**，而不是分支名。
- 因此暂停期间推进分支只改变 `live_tips`，不会改变本会话的比较对象；页面会并排显示记录提交与当前 tip。
- 推进操作直接写入样仓的裸仓库（`read-tree` + `update-index` + `commit-tree` + `update-ref` 带旧值校验），无需工作区。

### 浅历史下的基准可信规则

设浅边界集合为 `B`（`.git/shallow` 中的提交，其父提交被截断）。计算得到的唯一合并基准 `M` 只有在**所有浅边界都能从 `M` 到达**（即都是 `M` 的祖先）时才被确认。

理由：被隐藏的提交都位于某个边界之下；若每个边界都是 `M` 的祖先，则所有隐藏提交也都是 `M` 的祖先，不可能与 `M` 并列成为另一个极大共同祖先。此时截断图上的唯一基准就是完整历史上的唯一基准。

反之，若存在不在 `M` 祖先范围内的浅边界，截断处可能藏有第二个基准：未到上限则继续加深（阶段 `partial`），已到上限则给出全量建议（原因码 `shallow-limited`）。找不到基准时同理；完全没有浅边界却找不到基准，说明历史确实无共同祖先（`no-base`）。

### 目录变化与镜像映射

`git diff --name-status -z --find-renames <base> <candidate>`：

- **重命名**记录计入**新旧两边**，文件跨镜像目录移动时两个镜像都会被选中。
- 复制的源路径不计入，目标路径计入。
- 删除计原路径，新增计新路径。
- 公共目录命中 → 全部镜像；否则每个至少命中一个路径的镜像入选；未命中任何配置目录的路径会在页面列出但不触发构建。
- 路径按目录前缀匹配（`services/api` 不会误匹配 `services/api-v2`）。

## 配置

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `DATA_DIR` | `./data` | 会话与缓存仓库根目录 |
| `SAMPLE_REPO_PATH` | `$DATA_DIR/sample-repo` | 样仓路径（缺失时自动生成） |
| `COMMON_PATHS` | `shared,deploy` | 公共目录，逗号分隔 |
| `IMAGES_JSON` | 内置 `api`/`web` | 镜像配置，如 `[{"name":"api","dirs":["services/api"]}]` |
| `FETCH_STEP` | `2` | 每次加深的深度步长 |
| `DEFAULT_MAX_DEPTH` | `20` | 首页深度上限默认值（硬上限 100） |
| `FETCH_TIMEOUT` | `180` | 单次拉取超时（秒） |
| `FLASK_SECRET_KEY` | 开发用占位 | 会话 flash 消息签名 |
| `SEED_SAMPLE_REPO` | `1` | 设为 `0` 关闭自动生成样仓 |

服务按 `IMAGES_JSON` 决定镜像；样仓内路径需与之对应。

## 主要文件

```
app/
  __init__.py     Flask 应用工厂与路由（含回执提交、重判、JSON 接口）
  config.py       环境配置、镜像/公共目录校验
  gitops.py       git CLI 封装、diff 解析、构建选择、样仓推进、目录树快照比对
  releases.py     回执校验、摘要沿用规则、生效清单装配（纯逻辑，可单测）
  store.py        会话持久化、拉取/暂停状态机、回执状态机、生效清单原子落盘
  sampledata.py   样仓生成
  templates/      首页、会话页、状态片段、回执/清单片段
  static/         样式
tests/            单元 + 真实 git 集成 + HTTP 流程测试
wsgi.py           入口
Dockerfile / docker-compose.yml
```

生效清单文件：`DATA_DIR/active-manifest.json`（命名卷 `build-filter-data` 内，重启保留）。

## 已知限制与余项

- **单进程写入**：会话 JSON 与进程内锁假定单 worker（Compose 中固定 `--workers 1 --threads 8`）。多进程部署需改为共享存储/数据库与跨进程锁。
- **记录提交必须仍可取得**：若样仓强制推送后执行 GC 清掉被记录的提交，`git fetch <sha>` 会失败。当前样仓关闭自动 GC；接入真实仓库时应关闭服务端 `gc.auto`/保留策略，或固定到不可变的 tag/引用。
- 服务端需允许按 SHA 拉取（样仓已配置 `uploadpack.allowAnySHA1InWant` 与 `uploadpack.allowReachableSHA1InWant`）；真实远端若禁止按 SHA 获取，需要改为拉取分支 ref 并在本地校验 SHA。
- 浅拉取以整仓 `.git/shallow` 记录，多次 `--depth` 递增拉取按 git 语义工作；不支持在已有非浅历史仓库上混用。
- 页面无鉴权，仅面向受信内网/演示；生产需加认证与 CSRF 防护（当前表单无 CSRF token）。
- 未在真实 Docker 环境构建验证（本次环境无 Docker），Compose 文件做了静态校验，gunicorn 启动命令已实测。

## 实测记录

见 `NOTES.md`（实现说明、实测输出与核对结论）。
