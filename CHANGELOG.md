# Changelog

本文件记录本项目（MoneyPrinterTurbo fork / ChangoFilm）所有值得注意的变更。
格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循语义化版本（主.次.修订）。

> **双项目版本体系互为独立**：本仓库（外层，Python）的版本由 `app/__init__.py` 与 `pyproject.toml` 双写升版（v1.x）。工作区内嵌套的独立子仓库 `opensources/changovideo`（ChangoVideo，Node/pnpm）由 changesets 管理（0.x），其变更日志见该仓库内 `packages/changovideo/CHANGELOG.md`、`apps/desktop/CHANGELOG.md`、`packages/shared/CHANGELOG.md`；`opensources/social-auto-upload`（sau）子仓库另有自己的提交记录。两套版本号互不相关。部分迭代的代码变更落在嵌套仓库（外层仅承载文档与升版），相应条目注明"变更归属"。

## [Unreleased]

## [1.17.1] - 2026-12-15

### 修复

- 视频合成不再留下 0 字节的 `temp-clip-*.mp4`：片段临时路径改用 `mkstemp` 预留后立即删除空占位，进程在编码器写入前被终止也不会在输出目录或当前目录留下空文件。

### 变更

- 两份文档中指向已归档验证脚本与配乐打包/上传脚本的路径改到归档位置 `.archive/2026-12-15/`（本地不入库），并各加一条订正说明。

## [1.17.0] - 2026-12-12

### 新增

- ComfyUI 本地制作队列可视化：服务层 `app/services/comfy_local.py` 新增只读入口 `queue_snapshot()`（never throws，返回 online/base_url/running[]/pending[]）与 `queue_raw()`（透读 ComfyUI 原始 `/queue`），按图内节点解码每项工作的 workflow 分类（fl2v/t2i-ipadapter/t2i/video/image/other）、create_time（绘世 v0.31.1 repack 回毫秒，按量级归一为秒）、client_id→source/mine、steps/frames/fps/duration/width/height；控制层新增只读端点 `GET /api/v1/comfy/queue`（`app/controllers/v1/catalogs.py`）。不给耗时/ETA（ComfyUI 自己不报，不估算），无 client_id 时 source 留空，认不出的图归 other。

## [1.16.0] - 2026-12-09

### 新增

- 短剧工作流新增校验规则 9–12 与镜头 `speaker` 字段、ledger 顶层 `style` 句：近景/特写少人镜头须改用 Ref2VA 或 reverseOf、已有录音的角色台词必须 lock、多人帧台词必须点名说话人、角色外观共享词组告警；`changovideo story --batch` 全新开跑先做首镜探针（每场景只渲首镜，`--all` 一次渲完，`--force` 不受影响），每镜渲完自动留档首帧到 `assets/frame/<id>.png`。（变更归属：`opensources/changovideo` 子仓库 `packages/changovideo`，外层仅承载文档与升版）

### 变更

- 分镜批准指纹按场景作用域化（`sceneGateKey`）：改台词/配音/时长或其他场景变更不再作废本场景视觉批准，存量旧全局 key 批准保持兼容；shotPrompt 追加人数约束与 speaker 锁定措辞；批准 CLI 提供 did-you-mean 与待批核对清单；h3-drama SKILL 增补风格纪律（blocking still 必须原样带 style 句与 master 画风词）。（变更归属：同上）

## [1.15.0] - 2026-12-06

### 新增

- 内置离线配乐的状态对用户与大模型都可见：新增 `GET /api/v1/score-synth/status`，提供轻量探测与深度校验两级结论（就绪 / 缺资产 / 当前平台无包 / 不可用 / 深度检测未过），缺资产时给出官网下载指引；同一份运行时事实注入脚本方案 prompt，模型不得承诺当前环境渲染不出来的配乐。Streamlit 与 React 的音乐设置卡片、API 与素材页的就绪口径统一。
- 新增第五个「音乐」能力组与三槽故障转移链：`GET /music-sources` 暴露 score_synth / sonilo / elevenlabs 及各自就绪状态（就绪判定统一走各服务自己的 `is_enabled`）；任务链按「任务自选 → `app.music_source` → `music_source_backup1/2`」去重过滤后逐个尝试，预检阶段整链不可用即提前失败并指名缺什么。
- 可编辑乐谱规格接入创作流：`VideoParams` 新增 `score_spec`（dict、JSON 文本或文件路径）；`POST /score-synth/spec` 由大模型按简报写出规格，`POST /score-synth/spec/validate` 回答「是否合法、时长多少」并预览对齐结果，两者都不渲染且恒带 `audition_required`；CLI 新增 `--score-spec`；Streamlit 与 React 创作面板提供资产就绪提示、简报输入、生成按钮、可编辑 JSON 编辑器与校验反馈。

### 变更

- 内置离线配乐按视频实际时长改写规格小节数（截断或重复延长，任务链把配乐交给混音后不循环），改写结论通过 `score_synth_bgm_fitted` 告警如实告知用户；截断会清空某声部时抛 `ScoreFitError` 并指名该声部。任务未提供规格时该来源如实判定不可用并降级，绝不拿内置示例规格冒充用户的选择。
- 任务链新增 `music_source_switched` / `music_all_sources_failed` / `music_mix_failed` 三种告警，混音失败不再算到已经成功的来源头上；Sonilo 与 ElevenLabs 的失败提示改为「故障转移链继续尝试」，与任务链的实际行为一致（原措辞声称成片没有背景音乐）。
- 14 个 WebUI 语言包与 frontend 的 zh / en 同步补齐新增键。

## [1.14.0] - 2026-12-04

### 新增

- 新增内置离线配乐生成工具 `app/services/score_synth/`：`spec` 校验规范化、`vendor/build_project.py` 翻译成 music-skill 工程、`pipeline` 子进程跑 build/validate/review/render/analyze、`acceptance` 按固定门槛验收、`toolchain` 解析布局并注入环境、`downloads` 维护资产清单；CLI 提供 `doctor` / `render` / `selftest` 三个命令（退出码 0/1/2/3，3 表示缺模型与运行时资产并打印下载指引）。
- 配乐资产改为官网下载：music-skill v0.12.1 脚本与文档随主程序入库（`opensources/music-skill/skill/`，整体 MIT，含两个 GPL-3.0-or-later 文件），音色库 / FluidSynth / NumPy 目录包由用户从 `https://media.changovideo.com/score-synth` 下载后解压到 `opensources/music-skill/runtime/`，清单同时给出包与解压后文件各自的 SHA-256。

### 变更

- 渲染子进程改用主程序解释器并通过 `PYTHONPATH` 注入 NumPy 2.1.2 目录包（不再使用不可重定位的隔离 venv）；FFmpeg 复用主程序自带二进制，只记录实际 SHA-256 不钉版本。

## [1.13.0] - 2026-11-28

### 新增

- 素材库页新增"公共素材"TAB：跨所有项目共享的文档空间（`storage/material_docs`），任意任务均可浏览并引用其中的 TXT/MD 文件与文件夹。
- "任务素材""公共素材"两 TAB 内支持通过 UI 直接创建/编辑/删除 TXT/MD 文件与空文件夹；后端新增服务 `app/services/material_docs.py`（public/task 两作用域 CRUD，安全纪律对齐 material_upload/file_security）与 REST 端点 `app/controllers/v1/materials.py`（tree/file/folder，统一 verify_token 鉴权）。
- 前端新增 `features/library/useMaterialDocs.ts` API 封装与可复用 `FileManager.tsx` 文件管理器组件，i18n 向 zh/en 各注入 19 个新键并平铺至全部语言包。

### 变更

- `app/router.py` 在 plans 路由之后挂载 materials 路由，不改动既有渲染流水线。

## [1.12.1] - 2026-11-24

### 新增

- 建立双项目变更日志机制：外层新增本 CHANGELOG.md（Keep a Changelog 风格，回填 1.3.9–1.12.0 全部版本条目），迭代升版流程新增 CHANGELOG 同步步骤（iteration-doc agent 第 3 步）。

### 变更

- ChangoVideo 子仓库：三份 CHANGELOG 头部包名由 openfilm 系更正为 changovideo 系，新增离线升版字节校验门禁 `scripts/verify-changelog.mjs`（推送前强制执行），离线 bump 非字符损坏修复模式固化进两个 agent 文档。

## [1.12.0] - 2026-11-23

### 新增

- API 任务队列路径实时日志修复：工作线程安装线程级 loguru sink，右侧日志列改造为悬浮 LogDock 组件。
- 素材库 / 成片库入口与三个后端端点（目录、详情、签名），可浏览历史素材与成片。
- 一键重启启动脚本 `start-web.bat`（按端口与进程身份安全清理后重启并打开浏览器）。

### 修复

- 无鉴权 Mode A 部署下 `get_media_secret()` 直接抛错导致签名媒体整体 500；修复为落盘随机兜底密钥。

## [1.11.1] - 2026-11-22

### 修复

- `webui.bat` 删除 `uv run` / PATH `streamlit` 两条全局环境回落路径，强制使用项目内置解释器。
- 专业短剧旁白校验由"每个场景都必须有旁白"放宽为"至少一个场景有"，对齐 `plan_compiler` 允许静音空镜的既有设计。

## [1.11.0] - 2026-11-22

### 新增

- 浅色主题：dark/light 双模式，浅色模式以品牌 var 驱动规则覆盖 Streamlit 1.66 Emotion 硬编码样式。

### 变更

- 侧边栏精简：移除左导航品牌 lockup 与常驻主题面板；主题设置迁入设置页第五个「品牌主题」TAB。

## [1.10.0] - 2026-11-22

### 新增

- 僵尸发布进程探测器（`app/services/publish_zombies.py`，零新增依赖）：识别重启 WebUI 后遗留的 sau.exe 发布进程树（孤儿），任务管理面板警示区支持单个/全部一键整树杀灭；判定贯彻"宁可漏杀，不可误杀"。

## [1.9.0] - 2026-11-22

### 新增

- 抖音全流程拟人化：逐字符打字、三阶贝塞尔鼠标轨迹、钟形随机停顿，以及上传前预热 / 等待期微动作 / 发布后管理页浏览三个随机浏览场景；拟人层异常自动回退原生行为。（变更归属：`opensources/social-auto-upload` 子仓库）

## [1.8.1] - 2026-11-22

### 修复

- 抖音自动发布表单折叠根因修复：抗干扰清浮层代码盲删被新版 UI 复用的 `publish-mention-wrapper-*` 类名所包裹的表单容器；三处清理守卫修复后 headed 真发全程无人工干预成功。（变更归属：sau 子仓库）

## [1.8.0] - 2026-11-21

### 新增

- 统一服务商配置页：散落各处的服务商 Key 表单收敛一处，能力矩阵只声明真实已接线能力。
- 三槽备用源体系：素材来源、配音、LLM 三条链支持"第一优先 + 备用 1 + 备用 2"，主源未配置时预检/调用点自动切换，不再直接失败。

## [1.7.0] - 2026-11-20

### 新增

- 脚本方案专业模式生产实施（B2–B8）：ScriptPlan fail-closed 模型与 LLM 方案生成、ComfyUI/ACE-Step 本地引擎 provider、方案驱动执行与确定性渲染门禁、首尾帧衔接与边界跳变审查、系列/对白持久化、创作向导/脚本方案/系列管理三个新页、逐场景转场与 ASS 字幕烧录。专业模式 opt-in，无方案时快速流水线行为零变化。

## [1.6.0] - 2026-11-20

### 新增

- 脚本方案（ScriptPlan）专业模式完整解决方案文档与可交互 Demo（简单/专业双轨 + 五步创作向导 + 低成本 AI 短剧系列方案），本轮不改生产逻辑代码。

## [1.5.0] - 2026-11-20

### 变更

- WebUI 重构为三列布局（左导航 11 页 + 中功能页 + 右生成日志，两列独立收起）；设置子页提升为一级页。

### 新增

- 任务↔参数绑定（params.json 快照、顶栏项目切换器、脏检测三选确认、complete 锁定另存）与预设库（保存/导入导出/一键应用）。

## [1.4.0] - 2026-11-19

### 新增

- 国内平台免费自动发布通道：封装 bundled social-auto-upload 的 `sau` CLI 子进程，与既有 Upload-Post 通道形成双通道路由（抖音/视频号/小红书/B站），共用发布状态机、有界队列与 owner/恢复机制。
- 发布历史 TAB：追加式 JSONL 持久化每一次发布尝试，支持逐平台结果回看与一键重新发布。

## [1.3.9] - 2026-11-09 至 2026-11-14

### 修复

- TTS：`NoAudioReceived`（声音语言 ≠ 脚本语言）快速失败并点名声音，不再浪费 3 次重试；`zh-` 系声音置顶，避免字母序把 af 声音排到最前（2026-11-09）。
- `webui.bat` 单实例重启：新增 `webui_port.ps1` 端口探测与残留实例识别，外部占用者绝不误杀（2026-11-09）。

### 新增

- 以下三项代码变更归属 ChangoVideo 子仓库（`opensources/changovideo`）：
  - ChangoVideo Studio 公网访问（Cloudflare Tunnel，`video.` / `film.weclass.school` 双源公网接缝）（2026-11-13）。
  - Web 创作对话接入 Web Studio 并做成自适应 PWA（BYOK 模型设置、公网工具收紧）（2026-11-14）。
  - 公网助手自省能力：`changovideo status` 聚合命令，助手先查能力再作答（2026-11-14）。
