# 即梦（Jimeng）官方 CLI 视频渠道网关

内部渠道服务与 Studio AppDashboard。执行监听 `8000`（仅 Video MCP 服务身份访问），管理监听 `8001`（仅 Studio 受控代理与 Runtime `/v1/activity` 门禁访问）；不提供独立公网 MCP。

- 固定官方 CLI：`dreamina-canvas v1.6.0`（构建期校验 SHA-256，无运行时自更新）
- 首期能力：`seedance_2_6`、`seedance_2_6_flash`、`happy_wan`、`kling_4_5_preview`、`kling_4_5_preview_draft`、`kling_4_5_preview_promote`（样片转正片）
- 轻量检查：`python -X utf8 -m unittest discover -s tests`
- Dashboard 打包：`python -X utf8 -m jimeng_gateway.dashboard --source dashboard --output <空目录>`
