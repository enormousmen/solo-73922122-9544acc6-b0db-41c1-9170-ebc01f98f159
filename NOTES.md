# 实现说明与实测记录

## 1. 实现概要

| 关注点 | 做法 |
| --- | --- |
| 两端提交 | 创建会话时 `git ls-remote --heads` 解析并保存发布/候选 SHA |
| 限深拉取 | 每步 `git fetch --depth=N --no-tags <url> <sha>`，逐级加深，不超过用户设定上限 |
| 暂停/推进/继续 | 暂停只置标志；推进直接向样仓裸库写提交（plumbing）；继续后仍按固定 SHA 拉取与计算 |
| 合并基准 | `git merge-base --all`；0 个 / 多个 / 受浅历史限制分别处理 |
| 浅历史可信规则 | 所有 `.git/shallow` 边界都必须是基准的祖先，否则不确认 |
| 目录变化 | `git diff --name-status -z --find-renames <base> <candidate>`，重命名计两边 |
| 公共目录 | 命中 `shared`/`deploy` 等即全量；否则按镜像目录前缀匹配 |
| 全量建议 | 基准缺失、不唯一、浅历史无法确认、记录提交不可得、diff 失败 |
| 展示 | 两端记录提交 + 当前 tip、确认的基准、目录变化、构建清单与依据 |

关键文件：`app/store.py`（状态机与可信规则）、`app/gitops.py`（git 与 diff）、`app/sampledata.py`（样仓）。

## 2. 自动化测试

```bash
python -m pytest tests -q
```

结果（最后一次完整运行）：

```
...................................                                      [100%]
35 passed in 13.61s
```

覆盖：

- `tests/test_selection.py`（12）：diff 解析（修改/新增/删除/重命名/复制/空格与中文路径/截断输入）、单镜像、跨目录移动、公共目录、相似前缀不误判、未映射路径。
- `tests/test_store.py`（10）：真实 git 仓库上的单镜像选择、跨目录移动、公共目录改动、多基准、缺失基准、浅限制到全量并在加深后确认、边界不在基准祖先内的截断、暂停期间推进不影响固定提交、未暂停禁止推进与路径穿越、拉取失败不推进深度、会话隔离。
- `tests/test_web.py`（7）：首页分支列表、HTTP 全流程（拉取→暂停→推进→继续→清单）、推进只改 live tip、未暂停拒绝推进、非法会话/分支/深度、删除会话、健康检查。
- `tests/test_pages.py`（3）：全量阶段页面渲染、404、应用重启后会话与结论保留。

静态检查：

```bash
python -m pyflakes app tests wsgi.py   # 无输出
```

## 3. 端到端实测（gunicorn 单 worker / 8 线程，真实 HTTP）

启动：

```bash
DATA_DIR=/tmp/final-data SAMPLE_REPO_PATH=/tmp/final-data/sample-repo \
FLASK_SECRET_KEY=final FETCH_STEP=2 \
gunicorn --bind 127.0.0.1:5070 --workers 1 --threads 4 wsgi:app
```

七个场景（均为真实 git 拉取与计算）：

```
main<-feature/api-tweak(6)         phase=ready   code=confirmed       images=['api']
main<-feature/web-move(6)          phase=ready   code=confirmed       images=['api', 'web']
main<-feature/deploy(6)            phase=ready   code=confirmed       images=['api', 'web']
main<-feature/deep(4)              phase=full    code=shallow-limited images=['api', 'web']
main<-feature/deep(40)             phase=ready   code=confirmed       images=['web']
criss-a<-criss-b(8)                phase=full    code=multiple-bases  images=['api', 'web']
main<-feature/orphan(8)            phase=full    code=no-base         images=['api', 'web']
```

说明：

- `web-move`：文件 `services/api/legacy.py` 移至 `services/web/legacy.py`，diff 报 `R100`，两个镜像都入选。
- `deploy`：`deploy/k8s.yaml` 变化命中公共目录 → 全量。
- `deep(4)`：深度 4 时找不到基准（共同祖先在第 6 层）→ 受浅历史限制 → 全量；`deep(40)` 能确认基准，仅 `web` 变更。
- criss-cross 返回 2 个基准 → 全量；orphan 无共同祖先 → 全量。

### 暂停期间推进分支

```
pinned candidate before advance: 3efde98c12
pinned : {'release': '4e0e2ceda4bb...', 'candidate': '3efde98c1253...'}
live   : {'main': 'f6c78c0ac7ac...',      'feature/web-move': '3a1b988f9652...'}
advances: 2
phase ready depth 4 base ee5b93bd12
changed paths: ['services/web/app.js', 'services/api/legacy.py', 'services/web/legacy.py']
images: ['api', 'web']
pause files present: False
```

暂停期间分别向发布与候选分支提交（各新增一个文件），继续并拉取后：

- 记录提交（`pinned`）不变，当前 tip（`live`）已变；
- 合并基准与变更路径只基于记录提交，暂停期间新增的文件未出现在清单中；
- 页面为两个端各显示一个「已推进」徽标，并给出分支已推进的提示，同时列出记录提交与当前 tip。

### 重启持久化

对同一 `DATA_DIR` 重新创建应用实例（模拟容器重启），会话阶段与基准不变，页面正常渲染（`tests/test_pages.py::test_session_survives_app_restart` 亦覆盖）。

## 4. 交付前核对

- [x] 两个镜像各用一个源码目录（`services/api`、`services/web`），公共目录 `shared`、`deploy`。
- [x] 网页可选发布分支、候选分支、深度上限。
- [x] 创建即记录两端 SHA；后续只用固定 SHA 限深拉取。
- [x] 暂停期间可推进样仓分支；继续后仍按原 SHA 计算。
- [x] 唯一基准按「基准→候选」目录变化选镜像；重命名两边都算。
- [x] 基准缺失 / 不唯一 / 浅历史无法确认 → 全量建议，并给原因码。
- [x] 页面列出两端提交、确认的基准、构建清单。
- [x] Docker Compose 文件已提供并做静态校验；容器构建本身未实测（见第 5 节）。
- [x] 浅历史与分支推进均已试跑（第 3 节）。
- [x] 未提交到 git（用户未要求）。

## 5. 未能实测 / 余项

1. **Docker 构建与 `docker compose up` 未实测**：本环境无 Docker/podman。已完成：
   - `docker-compose.yml` 用 PyYAML 解析并断言服务、端口、卷、环境变量结构正确；
   - `Dockerfile` 的最终命令（gunicorn 同参数）已在本地实测通过；
   - 镜像内步骤仅使用 `python:3.12-slim` + `apt-get install git` + pip 安装，属常规操作。
   建议在具备 Docker 的机器上执行 `docker compose up --build` 复核。
2. **多进程部署**：当前持久化与锁是单进程设计，Compose 固定 `--workers 1 --threads 8`。多副本需换共享存储与跨进程锁。
3. **按 SHA 拉取依赖服务端配置**：样仓已开 `uploadpack.allowAnySHA1InWant`。若真实远端不允许，需要固定到不可变 ref 或改为拉分支后本地校验；若记录提交被强推+GC 清除，需要调整服务端保留策略。
4. **无鉴权 / 无 CSRF**：定位为内网演示，生产接入前需补认证与 CSRF。
5. **样仓会自动生成**，如需接入真实仓库，替换 `SAMPLE_REPO_PATH` 指向可由本地访问的仓库（同机裸库或文件 URL），并按需设置 `IMAGES_JSON` / `COMMON_PATHS`。
6. 本次运行产生的后台验证服务器可能因沙箱限制无法由当前用户终止（`kill` 返回 Permission denied），仅监听本地测试端口，不影响交付文件。
