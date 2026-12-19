# Sticker Factory · 从一张人物立绘生成一套表情包

用一张立绘确定角色身份，先生成并确认一张 Q 版母图，再用同一张母图派生表情。Codex 负责绘图，Antigravity（`agy`）负责读图和审核，Python 在本地切图、描边、配字、生成预览并打包。

**2026-12-19 实测**　已用 [examples/ob.png](examples/ob.png) 跑通四张基线（`projects/ob/`）、扩充至完整 24 张日常包并通过跨批次整套 AI 复核（`projects/ob-trial/`，95/100），同时验证了 `meme_card` 方形奶黄底粗线呆萌大头梗图派生（`projects/ob-meme/`）；并用新皇冠骑士立绘跑通了 6 张 `work` 打工包（`projects/crown-chibi/`，四宫格 + 余数单张均首轮通过）。21 项离线回归与安全测试全部通过。详细实测数据与待续任务见 [HANDOFF.md](HANDOFF.md)。

## 快速开始

在项目根目录使用 uv。Python 需 3.10 或以上。项目已包含 Pillow、PyYAML 的依赖锁和站酷快乐体。以下测试使用临时 PATH 中的模拟 CLI，不访问模型服务。

```bash
uv sync --locked
uv run --offline python -W error -m unittest -v
uv run sticker --help
```

### 新项目先试四张

下列示例新建 `demo`，不会覆盖已完成的 `ob`。先确认 Codex 和 agy 已登录。**真实生成及审核会将相关图片交给对应服务，可能消耗订阅额度。** 项目使用现有 CLI，没有配置按量付费 API 的回退路径。

```bash
uv run sticker generate examples/ob.png --name demo --count 4
# 对照 projects/demo/original.png，确认 character.json 和 master.png 后执行
uv run sticker resume demo --approve-master
```

| 参数 | 用法 |
| --- | --- |
| `--master ./母图.png` | 使用已有透明母图，仍执行角色分析并等待确认 |
| `--master-candidates 3` | 生成 1 至 4 张候选母图并由 agy 自动评分选优；确认前可用 `select-master` 切换 |
| `--auto-approve-master` | 候选母图评分至少 90 且无严重瑕疵时自动确认并继续生成表情；否则仍停在 `confirm` |
| `--style chibi` | 内置七套风格：[日系Q版](sticker/styles/chibi.yaml)、[粗线呆萌大头涂鸦](sticker/styles/meme.yaml)、[方形奶黄底大头梗图](sticker/styles/meme_card.yaml)、[原画半身](sticker/styles/original.yaml)、[轻松涂鸦](sticker/styles/doodle.yaml)、[复古像素](sticker/styles/pixel.yaml)、[立体黏土](sticker/styles/clay.yaml)，也可传 YAML 路径 |
| `--pack daily --count 4` | 取 [日常 24 张](sticker/packs/daily.yaml) 的前四项。也可选 [工作 6 张](sticker/packs/work.yaml) 或自定义 YAML。新建整套用 `--count 24` |
| `--layout grid` | 默认每四项一组，余数逐张画。用 `single` 全程逐张画 |
| `--review ai` | 新项目默认用 agy 审核。选 `local` 只做本地图片检查，角色分析仍使用 agy。也可在确认母图时设置 |
| `--pack-review` | 单批全部通过后自动执行跨批次整套一致性 AI 复核（需 `--review ai`） |

`generate` 保留输入原件并按 EXIF 转正。角色档案、原图和母图摘要、风格及动作清单保存在项目内。在 `confirm` 阶段可用 `uv run sticker select-master demo 02`（或 `--file ./母图.png`）切换母图。确认后，当前版本的所有批次都使用同一对参考图和锁定的角色档案；如需为同一角色更换母图或切换新风格，可使用 `sticker version create` 派生新版本并自动归档旧版本。

### 查看和重新导出

每个项目位于 `projects/<角色名>/`。先看 `preview.png`，再从 `output/transparent/` 取无字 PNG，从 `output/with_text/` 取带字 PNG。`stickers.zip` 包含两套，默认边长 512 像素。

改配字时编辑该项目的 `captions.yaml`，保留带引号的三位编号。随后运行以下本地命令，边长可设为 128 至 1024。缺字或文字过长会报错。

```bash
# 查看所有项目或指定项目的实时进度、文件锁状态与下一步建议（可加 --json）
uv run sticker status
uv run sticker status demo
# 仅在本地重新排版配字和尺寸，不调用模型
uv run sticker export demo --size 512
# 启动本地网页工作台（默认仅绑定 127.0.0.1:8765）
uv run sticker web --port 8765
```

### 扩充、补画、整套复核与多版本管理

以下涉及生图或 AI 审核的命令会调用模型。项目操作受进程级非阻塞文件锁（`.lock`）保护，避免并发修改同一项目。

```bash
# 四张日常表情补齐至 24 张，复用已有四张（可用 --on-conflict skip|renumber 处理旧编号冲突）
uv run sticker append demo --pack daily
# 只重画指定编号，保留旧候选历史
uv run sticker retry demo --ids 2,3 --reason "加强表情，保持原有发饰"
# 新增自定义动作（自动避开 001-024 模板保留区，默认从 025 起分配，也可用 --id 指定）
uv run sticker create demo "抱着奶茶开心地打滚" --text "快乐加倍"
# 对已完成项目执行跨批次整套一致性 AI 复核（加 --auto-retry 可自动重画脱节编号）
uv run sticker review-pack demo
# 角色多版本归档、复用角色档案派生新风格版本及双向无损切换
uv run sticker version save demo --note "首版Q版定稿"
uv run sticker version create demo --style pixel --count 4 --note "复古像素版"
uv run sticker version list demo
uv run sticker version checkout demo v1
```

`append` 跳过编号和视觉描述均相同的条目；同一编号对应不同动作时默认报错，也可用 `--on-conflict skip` 跳过或 `renumber` 自动重编号。`work` 复用 `daily` 的 019 至 024。`create` 默认跳过内置模板与项目初始包的保留编号，从保留区之后递增分配，因此四张项目先 `create` 再 `append --pack daily` 也不会发生编号撞车。

### 中断与失败恢复

先运行 `uv run sticker status demo`（或查看 `tasks.json` 及 `logs/<阶段>-<次数>/`）。`status` 会通过共享文件锁探测原进程是否仍在运行：若原进程异常中断遗留 `running` 状态但已无活跃锁，会标记为 `interrupted` 并提示可安全恢复。

| 当前阶段 | 下一步 |
| --- | --- |
| `confirm` | 可选 `select-master` 切换候选母图，核对后用 `uv run sticker resume demo --approve-master` |
| `analyze`、`master`、`grid`、`single` | 处理权限、额度或文件错误后用 `uv run sticker resume demo` 重试当前步骤（多候选母图已生成的候选会保留） |
| `master_select`、`review`、`pack_review` | 同样用 `resume` 仅重审已保存的候选，审核调用失败不会触发重新生图 |
| `manual` | 查看未通过编号或整套复核意见，用 `retry --ids` 逐张补画。仍有未通过项时不导出新包 |
| `export` | 修正配字或文件问题后用 `resume` 重试本地导出 |
| `complete` | 无需恢复。修改配字或尺寸用 `export`，跨批次一致性检查用 `review-pack` |

## 环境检查

```bash
codex --version
codex login status
codex features list | grep image_generation
codex exec --help
agy --version
agy --help
agy usage
```

本次验证使用 Codex CLI 0.179.0 和 Antigravity CLI 1.6.0。受限沙箱可能阻止 uv 写缓存、agy 启动本地服务或 CLI 联网。请在有相应权限的环境运行。不要全局跳过工具权限检查。

## 项目缘起与目标

用户已经订阅 ChatGPT / Codex 和 Google Antigravity，并在本机安装了两个 CLI。希望给一张人物立绘，就能自动得到一系列风格稳定、能直接用于聊天的表情包。以后换人物能复用动作模板，给老人物加新表情也能延续原来的画风。

项目单独放在 `/root/dev/sticker-factory`，与 `/root/dev/notes` 平级。用户明确要求 Python 用 uv 或 venv，这里选 uv 管理项目内的 `.venv`。优先利用已有订阅，先验证 CLI 能否稳定完成工作，不默认切换到另外计费的 API。原图和候选图会在调用相应 CLI 时交给对应服务处理，裁切、配字、打包在本机完成。

项目优先验证人物辨识度和整套一致性，随后再优化速度与额度消耗。当前以 Q 版半身、透明 PNG、中文配字为基线。下面说明设计取舍和后续计划。

## 为什么这样分工

| 组件 | 职责 | 选择理由 |
| --- | --- | --- |
| Codex CLI | 画母图、派生表情、补画 | 本机内置生图已开启，支持参考图。整套固定同一个绘图工具，减少线条和上色差异 |
| Antigravity CLI | 分析人物、独立看图审核 | 两份订阅都能参与，审核意见可以直接用于下一轮修改 |
| Python + Pillow + PyYAML | 串行调度、状态保存、切图、排版、预览与 ZIP | 固定规则交给本地代码，改文字、改尺寸时不用重新生图 |

Google 也有生图工具，可在未来单独测试另一条绘图路线。中途遇到额度不足先暂停并保存进度，避免同一套临时换画师。目前用 JSON 文件管理任务，等多个角色并行管理确有需要，再考虑 SQLite、Web 界面或本地模型训练。

## 怎样保持同一个人、同一套画风

原始立绘提供身份信息，通常没有规定 Q 版脸型、头身比和线条。若每张都从原画重新设计，模型会反复作出不同选择。若只参考上一张，又会积累偏差。因此先定一张视觉标准，再独立派生所有表情。

```text
原始立绘 → 提取角色档案 → 生成并选定母图 → 固定风格和动作清单
                                  ↓
                   每批均带原图、同一张母图和角色档案
                                  ↓
                    四宫格出图 → 检查边界 → 切图
                                  ↓
              本地检查 + AI 对照审核 → 不合格项单张补画
                                  ↓
                描边、配字 → PNG、预览和 ZIP → 人工复核
```

### 角色档案和母图

提取脸型、发型轮廓、发色、眼睛、服饰配色、标志性配件和不可变特征。区分角色自身左右和画面左右，无法确认的特征留空。下例是虚构示例。

```json
{
  "face": "圆脸",
  "hair": "银白长直发，齐刘海",
  "eyes": "蓝色圆眼",
  "outfit": "蓝白水手服",
  "accessories": "白色猫耳，角色左侧蓝色蝴蝶结",
  "must_preserve": ["白色猫耳", "角色左侧蓝色蝴蝶结", "右眼下方泪痣"]
}
```

母图默认正面半身、自然微笑、双手放松、透明背景、无文字和特效。支持 `--master-candidates 1..4` 生成多张候选母图并由 agy 按人物辨识度（40%）、风格（30%）、肢体结构（15%）、构图留白（15%）自动选优，也可在命令行或本地网页中手动切换，并通过 `sticker version` 管理同一角色的多套版本。

### 风格和动作分开维护

内置七套风格模板（`chibi` 日系Q版、`meme` 粗线呆萌大头涂鸦、`meme_card` 方形奶黄底大头梗图、`original` 原画半身、`doodle` 轻松涂鸦、`pixel` 复古像素、`clay` 立体黏土；其中 `meme_card` 通过 `card_background` 与 `card_zoom` 在本地自动为 `with_text` 合成浅奶黄纯色底与怼脸放大构图，同时 `transparent` 仍保留透明切图），以下为 `sticker/styles/chibi.yaml` 示例。

```yaml
name: 日系Q版
proportion: 二头身
composition: 正面半身为主
outline: 深棕色粗轮廓
coloring: 赛璐璐平涂，单层阴影
background: transparent
padding: 0.08
constraints:
  - 保持母图的头身比、脸型、眼睛画法、配色和线条粗细
  - 保留原有配饰，禁止新增服装和无关道具
  - 无文字、无水印、无背景装饰
```

[日常动作清单](sticker/packs/daily.yaml) 中每项需要唯一的三位数字字符串 id，以及 name、expression、pose、effects、text 五个字符串。只把视觉描述交给绘图模型，text 单独保存在项目的配字文件中。

```yaml
- id: "001"
  name: 开心
  expression: 弯眼开怀大笑
  pose: 举起一只手挥手
  effects: 两颗黄色星星
  text: 好开心！
```

| 编号 | 动作 |
| --- | --- |
| 001–004 | 开心、生气、委屈、震惊 |
| 005–010 | 早安、晚安、谢谢、好的、拜拜、辛苦啦 |
| 011–012 | 大哭、害羞 |
| 013–018 | 疯了、吃瓜、躺平、灵魂出窍、暗中观察、无语 |
| 019–024 | 收到、正在摸鱼、马上就好、下班啦、不想上班、在忙 |

## 生成、审核和恢复策略

1. **调用隔离**　[runner.py](sticker/agents/runner.py) 使用参数数组和超时，每次在独立目录中运行，记录参数、标准输出、标准错误、退出码和耗时。[Codex 适配器](sticker/agents/codex.py) 需要本次新生成且能解码的 PNG。模型返回的文本不会作为命令执行。
2. **读图校验**　[agy 适配器](sticker/agents/antigravity.py) 在分析副本或审核拼图下方附随机六位数字，核验读图结果和 JSON 字段。审核拼图包括原画、母图和最多四张候选。原件、绘图参考和成品均不带校验码。
3. **本地检查**　检查尺寸、透明度、有效前景、边界和完全重复的切片。四宫格单格要求至少 1% 透明分隔带防止跨格；单张母图与单张出图要求四周保留至少 1 像素全透明闭合边界防止前景裁切。分隔带按前景包围盒判断，不能识别所有视觉瑕疵。四宫格中单格不合格时保留其他正常格；整张文件缺失、损坏或四宫格尺寸不合要求时停止并记录错误。
4. **AI 审核与整套复核**　单批审核按人物 35%、画风 25%、动作 20%、结构 10%、构图 10% 加权，至少 90 分且无 `critical` 标记才通过。整套复核（`review-pack` / `--pack-review`）将原画、母图与全部已通过切片拼合校验（超过 36 张自动分页汇总），识别跨批次比例、线宽或配色脱节的单张编号。
5. **补画、文件锁和恢复**　每张最多自动补画两次，带上前次反馈；自动整套复核发现脱节项时最多自动触发一轮单张补画，仍未通过转入 `manual` 人工复核。写操作全程持有 `.lock` 排他文件锁，每步原子更新 `tasks.json`，全部通过才替换成品导出。
6. **输出与本地网页**　Pillow 等比例缩放，扩张 alpha 生成白色描边，中文按宽度自适应字号。`sticker web` 基于标准库 `ThreadingHTTPServer` 提供零外部框架依赖的本地工作台，默认仅监听回环地址并启用 `Host`、CSRF 令牌、内置模板白名单与符号链接防护。

## 代码与数据布局

| 路径 | 内容 |
| --- | --- |
| [sticker/cli.py](sticker/cli.py) | 十一个子命令（`generate`、`select-master`、`resume`、`export`、`append`、`create`、`retry`、`review-pack`、`status`、`version`、`web`）入口 |
| [sticker/web.py](sticker/web.py) | 本地 Web 管理界面与 JSON API 服务 |
| [sticker/agents/](sticker/agents/) | CLI 调用、提示词、读图、母图选优、单批与整套复核协议 |
| [workflow.py](sticker/pipeline/workflow.py) | 项目锁、初始化、状态机、多候选母图、版本管理、追加和重试 |
| [batch.py](sticker/pipeline/batch.py) | 分批调度、候选记录、单批审核、整套复核阶段与单张补画 |
| [images.py](sticker/pipeline/images.py) | 检查、切图、描边、配字、总览和 ZIP |
| [sticker/styles/](sticker/styles/) | 七套内置风格模板（`chibi`、`meme`、`meme_card`、`original`、`doodle`、`pixel`、`clay`） |
| [sticker/packs/](sticker/packs/) | 内置动作清单（`daily` 24 张、`work` 6 张） |
| [tests/](tests/) | 离线回归测试、Web 安全测试和模拟 CLI |
| `projects/<角色>/` | 原图、母图、角色档案、任务状态、配字、版本快照（`versions/`）、原始候选、日志及成品。由 Git 忽略 |

## 后续计划

已完成 24 张日常包实测、跨批次整套 AI 复核、多风格模板、多候选母图选优、角色多版本管理及本地网页界面。后续可根据更多角色和不同风格模板（原画、涂鸦、像素、黏土）的实图生成反馈继续校准审核阈值，并按需探索 3×3 九宫格布局、自动动作策划或其他生图模型路线。

## 参考资料

- [Codex 内置生图、参考图和额度](https://learn.chatgpt.com/docs/image-generation) · [Codex 非交互运行](https://learn.chatgpt.com/docs/non-interactive-mode)
- [Antigravity 模型与生图工具](https://antigravity.google/docs/models/) · [无交互模式及权限](https://antigravity.google/docs/cli/headless/) · [查询额度](https://antigravity.google/docs/cli/commands/usage/)
- [Google Fonts 站酷快乐体来源](https://github.com/google/fonts/tree/main/ofl/zcoolkuaile) · [随字体附带的 SIL OFL 1.1](sticker/fonts/OFL.txt)
