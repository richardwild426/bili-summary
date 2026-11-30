# 私密投稿复盘

工作日晚上从 B 站作者后台检查当天的私密稿，读取平台生成的中文 AI 字幕，整理股市复盘，渲染为 PNG，发到指定飞书群。每条稿件单独处理，多 P 字幕保留分 P 和原始时间戳。任务可以先停在字幕阶段，之后再配置模型。

本项目参考 [stock-review-workflow 的流水线](https://github.com/richardwild426/stock-review-workflow/tree/cd110e4)。本地实现使用作者登录态、独立的模型 API、中文长图和 SQLite 检查点。运行环境为 macOS 或 Linux，Python 3.11 及以上。

## 先看图片

在项目目录运行以下命令。预览使用随项目提供的合成样例，数据处理始终在本机完成。

```sh
uv sync --frozen
uv run bili-summary preview
```

输出在 `preview/`。如运行机缺少 Chromium 或 Chrome，可用 `uv run playwright install chromium` 安装渲染所需浏览器。Linux 主机还需安装中文字体，例如 Noto Sans CJK SC。预览文件也可通过 `--input` 替换，格式见 [demo.json](bili_summary/demo.json)。

## 分阶段接入

运行时从环境读取配置。可由本机的凭据管理程序注入，也可在项目目录复制 `.env.example` 为仅本机可读的 `.env`，再使用下面的 `uv run --env-file .env`。请将登录凭据留在运行机，限制配置文件和产物目录的访问权限。

| 阶段 | 配置项 | 用途 |
|---|---|---|
| 读取字幕 | `BILI_UID`、`BILI_COOKIE` | 创作者本人的 UID 和经授权的 B 站登录 Cookie。UID 用于核对实际登录身份，Cookie 为请求头值 |
| 生成总结 | `MODEL_API_KEY`、`MODEL_ID`、`MODEL_BASE_URL` | 服务商的 API Key、模型 ID 和兼容 Chat Completions 的 API 根地址（包含版本路径，例如 `https://provider.example/v1`） |
| 发送群消息 | `FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FEISHU_CHAT_ID` | 飞书自建应用及目标群的 chat_id。应用需启用机器人、获得图片上传和发消息权限，机器人已加入该群且可发言 |

**1. 先验证私密字幕。** 选择一个确认有私密投稿且已生成 AI 中文字幕的日期。首次投稿在该日 23:00 或之前。运行机自行提供有效登录态，脚本读取它并核对 UID。它不会自动续登。

```sh
uv run --env-file .env bili-summary run --stage subtitles --date YYYY-MM-DD
uv run bili-summary status
uv run bili-summary export --bvid BVxxxxxxxxxx --output data/private-review.json
```

导出文件含标题、日期和每段的 `part/start/end/text`，时间单位为秒。每个分 P 从自己的播放起点计时。导出时使用新的输出文件名。建议抽查各分 P 开头、居中和末尾的字幕。B 站作者后台和字幕读取依赖网页接口，实际能否返回该私密稿的 AI 字幕，需要在作者身份下验证。

**2. 接入模型再出图。** 配齐模型配置，再处理同一个日期。加上 `--from-cache` 可以直接处理已保存的字幕，此时只需提供对应的 UID，无需重新连接 B 站。只在这个阶段向指定的模型地址提供标题、日期及字幕。模型结果须符合复盘结构并标注字幕依据，验证通过后才出图。

```sh
uv run --env-file .env bili-summary run --from-cache --stage render --date YYYY-MM-DD
```

PNG 存放在 `data/reports/日期/BV号/`。内容依次呈现核心定性、行情逻辑、观点辨析、板块主线、下个交易日应对、中期节奏、其他补充和一句话总结。按当期内容选用章节，过长时分页。

**3. 在指定群发图。** 配齐飞书参数后，下面的命令会把完成的图片实际发送到配置的群。第一次联调请指向测试群。

```sh
uv run --env-file .env bili-summary run --date YYYY-MM-DD
```

同一稿件、同一群共用一条发送记录。图片按页序放进一条消息，不附私密视频地址。回执保存在本地。[飞书上传图片](https://open.feishu.cn/document/server-docs/im-v1/image/create) · [飞书发送消息](https://open.feishu.cn/document/server-docs/im-v1/message/create)

## 工作日 23:00

```sh
uv run --env-file .env bili-summary schedule
```

这是前台常驻程序。运行机需在计划时段在线，可用已有的进程管理器托管。时区固定为 Asia/Taipei，工作日按周一至周五计算。调度器从 23:00 开始，当晚窗口内遇到临时故障或其他进程占锁会退避五分钟再试。在 23:45 前启动或恢复也能检查当晚批次。候选范围以当日 23:00 为截止。每天凌晨起至该截止时间首次投稿的私密稿才进入当晚批次，23:00 之后的投稿不自动补入。节假日仍按周一至周五检查，没有符合条件的稿件则静默跳过群推送。手动 `run --date` 可以检查明确指定的历史日期。

- 账号验证成功且完整查询到零条符合条件的稿件时，记录 `no_posts` 并结束。
- 已发现稿件但 AI 字幕未就绪时，调度器每五分钟只重查待处理稿件，最晚至 23:45。手动单次运行默认立即返回，可在当晚窗口加 `--wait-subtitles`。稍后可按原日期重跑。
- 缺少模型或飞书配置时分别停在 `awaiting_model` 或 `awaiting_feishu`。故障和待处理项写到本地运行日志；单次运行的退出码为 0（完成或无稿）、1（失败或等待字幕/回执）或 2（等待配置）。
- SQLite 保存字幕、结构化复盘、图片路径和发送回执。同一数据目录使用进程锁；查询状态和导出可在运行中进行。默认数据目录为当前目录下的 `data/`，可在子命令前传 `--data-dir`。
- 若发送请求超时或进程在提交期间中止，回执可能未知。此时冻结该稿件在该群的自动重发。查阅群记录后再选择下面一项。确认未送达后，按原日期重新运行。

```sh
uv run --env-file .env bili-summary resolve-delivery --bvid BVxxxxxxxxxx --message-id om_xxx
uv run --env-file .env bili-summary resolve-delivery --bvid BVxxxxxxxxxx --not-delivered
```

## 验证

```sh
uv run pytest -q
```

自动化测试使用合成稿件和模拟服务。真实私密稿的列表可见性、AI 字幕就绪时间、所选模型的输出质量和目标群的机器人权限需在接入时分别确认。
