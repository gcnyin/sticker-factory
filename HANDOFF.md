# Sticker Factory 交接记录

**2026-12-19 · 上海时间 · 工作目录 `/root/dev/sticker-factory`**

全部后续核心功能（项目文件锁、`status`、编号防冲突、整套一致性 AI 复核、7 套内置风格与本地方形梗图卡片合成、多候选母图选优、角色多版本管理、本地 Web 管理界面）均已分段实现并通过独立子代理代码与安全审查；`dist/` 已按最新代码重新构建，**21 项离线回归与安全测试**（`.venv/bin/python -W error -m unittest -v`）全部零警告通过。通用用法见 [README.md](README.md)。

## 当前项目一览（`uv run sticker status`）

`projects/` 与 `dist/` 被 Git 忽略，迁移或清理工作区前请先备份所需的项目目录与 ZIP 包。

| 项目 / 文件路径 | 风格与规格 | 当前状态 | 说明 |
| --- | --- | --- | --- |
| `projects/ob/` | `chibi` · 日常前 4 张 | `complete` | 首轮四张基线成品，原封未动 |
| `projects/ob-trial/` | `chibi` · **完整 24 张日常包** | `complete` | 完成 `003` 单张重画、新增 20 张 100% 首轮通过、整套 AI 复核 95/100（48 张 PNG） |
| `projects/ob-meme/` | `meme_card` · 日常前 4 张（`v2`） | `complete` | 通过 `version create` 归档 `v1` 并复用角色档案派生方形奶黄底粗线呆萌大头梗图 |
| `projects/crown-chibi/` | `chibi` · **打工包 6 张（`019–024`）** | `complete` | 新皇冠骑士立绘第 1 套（4 宫格 + 2 单张全部首轮通过，含 12 张 PNG） |
| `projects/crown-chibi-日系Q版打工包.zip` | 含中文命名单图 + 母图 + 总览 | 已打包 | 便于直接解压使用的中文命名归档包（14 个文件，4.0 MB） |
| `projects/crown-meme/` | `meme_card` · 打工包 6 张 | `master` (`pending`) | 已初始化并复用 `crown-chibi/character.json`，待运行 `resume` 生成 |
| `projects/crown-doodle/` | `doodle` · 打工包 6 张 | `master` (`pending`) | 已初始化并复用 `crown-chibi/character.json`，待运行 `resume` 生成 |
| `projects/crown-pixel/` | `pixel` · 打工包 6 张 | `master` (`pending`) | 已初始化并复用 `crown-chibi/character.json`，待运行 `resume` 生成 |
| `dist/sticker_factory-0.1.0-py3-none-any.whl` | 最新离线分发包 | 已重打 | 含全部 Python 模块、7 套内置风格、2 套动作包及站酷快乐体 |

## 本轮新增功能概览

1. **项目锁、`status` 与编号防冲突**　写操作全程通过 `O_NOFOLLOW` + `fcntl.flock`（`.lock`）做进程及线程级互斥；`sticker status [name] [--json]` 通过共享锁非破坏性探测运行态并识别崩溃遗留的 `interrupted` 状态；`sticker create` 默认跳过内置及项目初始模板保留编号（`001–024`），从 `025` 起分配（支持 `--id`），`sticker append` 支持 `--on-conflict {error,skip,renumber}`。
2. **跨批次整套 AI 复核与七套内置风格**　新增 `sticker review-pack <name> [--auto-retry] [--json]` 及工作流 `--pack-review` 阶段（超过 36 张自动分页汇总，自动补画最多 1 轮防死循环）；内置风格扩展为 `chibi`（日系Q版）、`meme`（粗线呆萌大头涂鸦）、`meme_card`（方形奶黄底大头梗图，通过 `card_background` 与 `card_zoom` 在本地将 `with_text/` 合成为浅奶黄纯色底怼脸放大卡片，同时 `transparent/` 仍保留透明切图）、`original`（原画半身）、`doodle`（轻松涂鸦）、`pixel`（复古像素）、`clay`（立体黏土）。
3. **多候选母图选优与角色多版本管理**　`generate` 支持 `--master-candidates 1..4`（增量持久化 `master_pool`，中断恢复不重画已完成候选）与 `--auto-approve-master`（低分或有 `critical` 瑕疵时安全停在 `confirm`），确认前可用 `sticker select-master` 切换或替换外部母图；新增 `sticker version list|save|create|checkout`，复用 `character.json` 派生新风格或新母图版本并双向无损切换，日志按版本前缀隔离。
4. **本地 Web 管理界面**　新增 `sticker web`（[sticker/web.py](sticker/web.py)），基于标准库 `ThreadingHTTPServer`，默认仅监听回环地址（支持 IPv4 `127.0.0.1` 与 IPv6 `::1`），内置 `Host` 白名单（含 `--allow-remote` 通配监听下的纯 IP 字面量 DNS Rebinding 防护）、`X-Sticker-Token` CSRF 校验、`Origin` 校验、内置模板名白名单、`O_NONBLOCK` + `O_NOFOLLOW` + `S_ISREG` 软链/命名管道防护及纯 DOM 防 XSS 渲染。
5. **单图与四宫格边界检查区分**　[images.py](sticker/pipeline/images.py) 的 `check_subject` 为四宫格切片保持默认 `1%` 透明分隔带检查以防跨格，对独立单图（`master.png`、`single.png`）使用 `border=1`（四周保留至少 1px 全透明闭合边界），避免带高耸皇冠等头饰的角色在轮廓完整未裁切时因边距不足 1% 被误判重画。

## 实测结果

本机环境为 Python 3.10、Pillow 12.3.0、PyYAML 6.0.3、Codex CLI 0.179.0、agy 1.6.0。

### 1. `ob` 系列：首轮四张、单张补画、24 张扩充与跨画风派生

| 项目 | 阶段与覆盖范围 | 耗时 | 实际结果 |
| --- | --- | ---: | --- |
| `projects/ob` | `analyze` + `master` + `grid-001` + `review-001`（`001–004`） | 约 7 分 15 秒 | 4/4 首轮通过（94.8–95.5 分） |
| `projects/ob-trial` | `single-001` + `review-002`（`003` 委屈重画） | 94.5 秒 + 42.3 秒 | 首轮通过（94.95 分，`action` 升至 95），两食指尖轻触，保留新旧两版历史 |
| `projects/ob-trial` | `grid-002..006` + `review-003..007`（新增 `005–024` 共 20 张） | 墙钟 17 分 15 秒 | **20/20 首轮全部通过**（自动补画 0 次），全套 24 张均分 **94.79**（92.75–95.80） |
| `projects/ob-trial` | `pack_review-001`（24 张横向一致性复核） | 83.2 秒 | **通过（一致性 95/100，`outliers: []`）** |
| `projects/ob-meme` | `v2-master-001` + `v2-grid-001` + `v2-review-001`（`meme_card` 4 张） | 118.5 秒 + 3 分 25 秒 | 跳过 `analyze`，4/4 首轮通过（95.55–96.35 分），同时导出奶黄底梗图与无字透明贴纸 |

注：`ob-trial` 新增的 6 次 Codex 调用在 `stdout.jsonl` 中均严格只触发 1 次内置生图（`img_items=1`）。该轮 7 次 `agy` 审核窗口前后 `agy usage` 的 Gemini 余量为周限额 `27% -> 23%`、五小时限额 `64% -> 48%`（含当前会话自身交互消耗，系上限参考）。

### 2. `crown` 系列：全身复杂骑士立绘 6 张打工包（`projects/crown-chibi`）

输入为白底 JPG 全身立绘（含高耸小皇冠、长细剑鞘与不对称长短袜）。在确认 `character.json` 时将 `must_preserve` 聚焦于上半身与腰间剑柄（去掉小腿袜与鞋子要求），避免模型强行把下半身塞入半身贴纸导致手指触底。

| 阶段 | 覆盖编号 | 耗时 | 实际结果 |
| --- | --- | ---: | --- |
| `analyze-001` | 提取角色档案（已同步复用到其余三套 `crown-*`） | 65.2 秒 | 准确识别银白外翘短发、头顶右侧红宝石金皇冠、左侧双四角星发夹、红瞳虎牙及骑士礼服 |
| `master-002` | Q 版半身母图 | 125.5 秒 | 1254×1254 透明底，皇冠、发夹、荷叶边领巾、露肩袖及腰间细剑柄完整无裁切 |
| `grid-001` + `review-001` | `019–022`（收到、正在摸鱼、马上就好、下班啦） | 142.3 秒 + 70.9 秒 | 4/4 首轮通过（94.05–96.0 分） |
| `single-001` + `review-002` | `023`（不想上班） | 177.9 秒 + 52.6 秒 | 首轮通过（94.8 分） |
| `single-002` + `review-003` | `024`（在忙） | 122.2 秒 + 58.5 秒 | 首轮通过（92.7 分） |

6 张表情（4 宫格 + 2 余数单张）**首次通过率 100%（6/6，自动补画 0 次）**，单张独立使用清晰传神（注：`023` 因“趴在桌面上”动作仅露桌面以上头肩，在 `preview.png` 总览中等高缩放后头围视觉占比略大于直立半身款，属正常构图差异）。

## 下次从哪里继续

```bash
cd /root/dev/sticker-factory
uv sync --locked
uv run --offline python -W error -m unittest -v
uv run sticker status
```

1. **继续生成皇冠角色的其余三套画风（已就绪，无需重复 `analyze`）**
   `crown-meme`（方形奶黄底粗线呆萌大头梗图）、`crown-doodle`（轻松涂鸦）、`crown-pixel`（复古像素）均已写入原图与优化后的 `character.json`，处于 `stage: master`。先查看 `agy usage` 确认额度后，按需逐套执行：
   ```bash
   # 生成母图 -> 查看 projects/<项目名>/master.png -> 确认并生成 6 张打工表情
   uv run sticker resume crown-meme
   uv run sticker resume crown-meme --approve-master

   uv run sticker resume crown-doodle
   uv run sticker resume crown-doodle --approve-master

   uv run sticker resume crown-pixel
   uv run sticker resume crown-pixel --approve-master
   ```
2. **本地网页浏览与改配字**
   运行 `uv run sticker web`（打开 `http://127.0.0.1:8765`）可直接在浏览器切换查看 `ob`、`ob-trial`、`ob-meme`、`crown-chibi` 等项目，在线修改配字并一键重导出 ZIP（不消耗模型额度）。
