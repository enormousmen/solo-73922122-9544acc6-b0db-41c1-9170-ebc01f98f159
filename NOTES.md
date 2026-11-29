# 实现说明与实测记录

## 1. 实现概要

### 1.1 构建筛选（原有）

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

### 1.2 预发镜像清单与构建回执（本次新增）

| 关注点 | 做法 |
| --- | --- |
| 只收固定候选回执 | 回执提交号必须等于会话 `pinned.candidate`，否则 `ReceiptError` 拒绝 |
| 摘要格式 | 提交号 40 位 hex；摘要 64 位 hex，可带 `sha256:` 前缀，统一存裸 hex |
| 首发须填齐 | 无生效清单时缺任一摘要 → `rejected`，不写生效文件 |
| 缺件挂起 | 有生效清单且缺摘要 → `comparing`，仅记录在会话内，不动生效清单；齐全回执可先行发布 |
| 目录树比对 | `git ls-tree -r -z` 取两提交的条目，按 `路径→(mode,blob hash)` 比较；增删/内容/模式任一不同即改动 |
| 沿用判定 | 缺件镜像的**全部源码目录 + 全部公共目录**在生效提交与候选提交间逐项相等才沿用其当前摘要 |
| 重判时点 | 重判时重新读取**届时生效**版本；通过则补全并发布，不通过置 `blocked` 并按镜像列出变化目录，生效清单保留 |
| 原子生效 | 候选提交号 + 全套摘要装配为 manifest，临时文件 `os.replace` 落盘 `active-manifest.json`，版本号递增 |
| 并发 | 全局 `_manifest_lock` 守护清单读改写；会话锁守护各自回执；单 worker 多线程共享 |
| 持久化 | 清单独立 JSON，会话回执随会话 JSON 落盘；同卷重启后网页与 `/api/manifest`、`/api/sessions/<id>` 可读 |
| 页面 | 会话页新增回执卡片（生效版本、提交表单、回执历史与重判按钮）；首页显示当前生效版本 |

回执状态机：`complete`（齐全待发布，提交即发布）/ `comparing`（比对中）/ `published`（已发布）/ `blocked`（需补建）/ `rejected`（非法）。

新增/改动文件：`app/releases.py`（新增，纯规则）、`app/gitops.py`（新增 `ls_tree_entries`/`directory_snapshot`/`directories_identical`）、`app/store.py`（清单持久化 + 回执状态机）、`app/__init__.py`（路由与 JSON 接口）、`app/templates/_manifest.html`（新增）、`app/templates/index.html`、`app/templates/session.html`、`app/static/style.css`。

## 2. 自动化测试

```bash
python -m pytest tests -q
```

结果（最后一次完整运行）：

```
..................................................................                                                          [100%]
66 passed in 17.20s
```

覆盖（在原 35 个之上新增 31 个）：

- `tests/test_releases.py`（19，纯逻辑/构造树）：摘要与提交号格式、表单空值保留、树快照在内容变化、模式翻转、文件增删、公共目录变化、gitlink 忽略、前缀边界等情况下的判定；首发拒绝、提交号不符、齐全发布、缺件挂起、重判沿用、源码/公共目录变化阻断、无生效清单拒绝。
- `tests/test_manifest.py`（12，真实 git + HTTP）：首发须填齐、提交号必须等于固定候选、非法摘要、真实树下沿用成功、公共目录变化阻断且列出需补建镜像并保留生效清单、**模式翻转算改动**、齐全回执穿插先行发布、待决回执按届时生效版本重判（阻断与沿用两个方向）、重启后网页与 JSON 持久化、页面渲染、404。
- 原 `test_selection.py` / `test_store.py` / `test_web.py` / `test_pages.py`（35）全部保持通过，无回归。

静态检查：

```bash
python -m pyflakes app wsgi.py tests   # 无输出
```

## 3. 端到端实测（gunicorn 单 worker / 4 线程，真实 HTTP）

启动（与容器内同一 gunicorn 命令，仅端口/目录不同）：

```bash
DATA_DIR=/tmp/e2e-data SAMPLE_REPO_PATH=/tmp/e2e-data/sample-repo \
FLASK_SECRET_KEY=e2e FETCH_STEP=5 \
python -m gunicorn --bind 127.0.0.1:5089 --workers 1 --threads 4 wsgi:app
```

走查脚本 `walkthrough.sh`（curl 全流程）实测输出要点：

```
2. 首发缺件被拒：首发回执必须填齐全部镜像的 sha256 摘要；active=None
3. 提交号不符被拒：只接收本会话固定候选提交 ea0b9d8ebd 的回执；收到的是 5ef5510b16
4. 齐全回执发布：serial 1 commit ea0b9d8ebd digests ['api','web']
6. 缺件挂起：state=comparing missing=['web']；active 仍为 serial 1
7. 穿插：另一会话齐全回执先行 → active serial 2 commit bb8c8b41b3
8. 按届时版本重判：state=blocked compared_against=bb8c8b41b3（=v2）
   rebuild=[{'changed_dirs':['services/web','deploy'],'name':'web'}]；active 保留 serial 2
9. blocked 回执再次重判被拒：只有“目录比对中”的回执才能重判（flash 经 302→GET 正常渲染）
10. 补齐缺件后发布：serial 3 commit 307287f35c，含全套摘要
11. 会话页正常渲染回执卡片
```

另做的**正向沿用**实测（相同候选树，第二笔只交 api、缺 web）：

```
recheck state: published carried: ['web']
active serial 5 web digest carried: a7613c5298837b0e == a7613c5298837b0e True
```

### 重启持久化（同一数据卷起新实例）

```
GET /api/manifest  → serial 3 commit 307287f35c digest-api 69ab79a870d98254
首页              → 版本 #3
会话页            → 回执历史保留（已发布 / 需补建 徽标均在）
```

落盘文件 `active-manifest.json` 含 `serial / commit / digests / source_session_id / receipt_session_id / published_at / carried_over`，写入用临时文件 + `os.replace` 原子替换。

## 4. 交付前核对

- [x] 回执只接收本会话固定候选提交号；不符即拒绝（HTTP 与单测均验证）。
- [x] 首发必须填齐全套 sha256；缺件不产生生效版本。
- [x] 缺件镜像仅在候选与当前生效版本间，该镜像源码目录与全部公共目录都相同时才沿用摘要。
- [x] 用样仓 Git 树比较：文件增删、内容（blob hash）、模式（mode）变化都算改动（含专门的模式翻转测试）。
- [x] 目录比对期间，另一笔齐全回执可先行发布；待决回执重判按**届时生效版本**（实测 `compared_against` 指向新版本）。
- [x] 重判不通过列出需补建镜像及变化目录，生效中的清单保持不变。
- [x] 候选提交号与全套摘要一起原子生效；同卷重启后网页与 JSON（`/api/manifest`、`/api/sessions/<id>`）均可读。
- [x] Docker Compose 可启动：文件经 PyYAML 结构校验，Dockerfile 的 gunicorn 命令与 `wsgi:app` 已本地实测；本环境无容器运行时，未实际 `docker compose up`。
- [x] `python -m pytest tests -q`：66 passed；`pyflakes` 无输出。
- [x] 未提交到 git（用户未要求）。

## 5. 未能实测 / 余项

1. **Docker 构建与 `docker compose up` 未实测**：本环境无 docker/podman。已完成：`docker-compose.yml` 用 PyYAML 解析并断言服务、端口、卷、环境变量结构；Dockerfile 最终命令（gunicorn 同参数）与 `wsgi:app` 导入已本地实测通过。建议在具备 Docker 的机器执行 `docker compose up --build` 复核。
2. **回执功能无需新增容器配置**：清单写入既有 `DATA_DIR` 命名卷，镜像目录与公共目录仍由 `IMAGES_JSON` / `COMMON_PATHS` 驱动；换镜像配置后规则自动适配。
3. **单进程写入**：清单锁与会话锁均为进程内锁，Compose 固定 `--workers 1 --threads 8`。多副本需换共享存储与跨进程锁。
4. **无鉴权 / 无 CSRF**：定位内网演示，生产接入前需补认证与 CSRF token。
5. **沿用判定依赖 Git 树可读**：生效版本提交与候选提交都必须存在于样仓（样仓关闭 GC 且允许按 SHA 拉取）。若记录提交被强推 + GC 清除，`ls-tree` 会失败并以「目录树比对失败」提示，不会误沿用。
6. 本次为端到端实测在本机启动了多个 gunicorn 实例（端口 5077/5088/5089/5090）；早期实例受沙箱权限限制无法由当前用户 `kill`（Permission denied），但均只绑定本地回环端口，不影响交付文件与数据卷结论。
