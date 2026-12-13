# New API models.dev Pricing Sync

复用现有 `new-api-model-status` Python 容器，在每天北京时间 04:00 同步 models.dev 的常规 token 定价。不是 New API 原生插件，不修改 New API 核心代码，也不增加独立容器。

## 范围

- 仅更新 New API 已配置渠道中的模型。读取渠道的链式模型重定向，按实际目标匹配官方供应商的模型价格。
- 优先匹配完整 ID；找不到时自动移除开头连续的 `[...]` 标签和 `/` 前的命名空间。保留原模型名写入价格，不修改渠道配置。
- 同时索引 models.dev 官方供应商条目的 `canonical_model_id`，支持官方规范名称与 API 模型 ID 不同的情况。精确条目 ID 优先；规范 ID 只采用该供应商自身的命名空间，同一规范 ID 的价格冲突时跳过该目标。
- 普通 token 价格仅来自 models.dev 的官方供应商目录；不读取 New API 已配置倍率作为价格来源，也不继承第三方渠道价格。未收录的模型保持原价并报告跳过。
- 模型名以 `-free` 结尾时，输入、输出、缓存读取和缓存写入倍率直接设为 0，不需要 models.dev 收录该模型。
- 同步输入、输出、缓存读取和缓存写入倍率，保留其他配置以及分组倍率。
- 按次计费、表达式计费、任务插件、阶梯价格、非文本输出、零输入价格和未匹配模型保持原样，不猜模型版本或价格。
- 同一个模型在多个启用渠道的目标不同，按渠道优先级降序、渠道 ID 升序选择第一个成功匹配 models.dev 官方价格的目标。渠道只提供模型映射，不提供价格。跳过缺价、计费不支持和 `-free` 目标，避免把非免费别名设成免费；所有目标均不可用时保持原价。无启用渠道时检查已配置的渠道。预览列出各渠道目标、跳过原因和实际选中的渠道。
- 调用 `GET/PATCH /api/option/model_pricing`，使用版本校验避免覆盖并发修改，写入后核验保存结果。
- 更新前保存价格快照；断网或错误时保留现有价格，失败后延迟重试。
- 支持 gzip 下载目录，减少传输量；JSON 解压后仍限制为 16 MiB，损坏或超限时不写价格。
- 页面和状态缓存至少 30 分钟更新一次；手动刷新保留，页面请求失败后仍会在 30 分钟后重试。

已在 New API `v1.0.0-rc.52`（`04dfcbb7128982d78b63a2ecb15f6d20c7305f44`）与 `python:3.12-alpine` 上验证。旧版本缺少此定价管理接口时不能直接使用。

## 部署

此仓库的控制脚本适配已有 `/root/newapi.sh`、`/root/newapi-manual/inject/` 和 SQLite `/root/new-api/data/one-api.db` 的部署，不是通用首次安装器。

已有部署上执行：

```sh
bash deploy_update.sh
newapi pricing preview
newapi pricing sync
newapi pricing status
```

部署脚本先备份原控制脚本、注入资源和 SQLite，再更新 `/root/newapi.sh` 与 `/usr/local/bin/newapi`。只重建 Python 状态容器，重载代理，不重启正在内部网络运行的 New API 主容器。保留原脚本的 DNS 配置，不改已有 About 页内容。

```sh
newapi pricing disable
newapi pricing enable
```

禁用仅停止价格更新，不关闭模型状态页面。`newapi inject disable` 则会移除状态容器，价格定时任务也随之停止。

## 配置与安全

首次配置由宿主机维护脚本在 SQLite 中创建独立的管理访问令牌，权限只包含 `option:read` 与 `option:write`，不读取或替换现有令牌。后续价格写入全部走管理 API，不直接修改价格表，也不挂载 Docker socket 或主服务会话密钥。

- 私有配置：`/root/newapi-manual/inject/pricing_config.json`，权限 `0600`。不要上传或公开此文件。
- 结果和价格备份：`/root/newapi-manual/pricing-state/`，目录权限 `0700`。
- 运行日志：`docker logs --tail 100 new-api-model-status`。
- 初次启动会等待下一次 04:00；有成功记录时，重启会补执行错过的每日任务。同一时间只允许一个同步进程运行。

配置中的 `providers` 可限制供应商，`exclude_models` 可排除手动管理的模型。`aliases` 可显式指定 `供应商/完整模型ID`，优先级高于自动渠道重定向匹配。只自动移除开头的方括号标签和命名空间，不删除 `-free`、日期、版本或其他后缀，不模糊匹配。`-free` 免费规则优先于价格来源和显式别名，但仍遵守排除列表及按次、表达式、任务插件计费保护。显式别名或供应商配置需要自行确认真实模型与价格一致。

例如 `[ais][tag]gemini-3.8-flash` 可以匹配 `gemini-3.8-flash`；`deepseek/deepseek-v4.1-flash-1017-free` 会直接设为免费，不会擅自变成其他付费版本。`deepseek-auto` 只从非免费目标中选择成功匹配的 models.dev 官方价格；未收录该目标时跳过该渠道，尝试下一个，即使目标在 New API 中有手工价格也不会继承。

例如渠道将 `deepseek-auto` 映射到 `deepseek-v4.1-flash-1017`，而 models.dev 的官方 `deepseek-flash` 条目声明 `canonical_model_id=deepseek/deepseek-v4.1-flash-1017`，则可以直接使用该官方条目的价格。其他渠道缺价或指向免费模型不会阻止这个成功匹配；不会删除日期、猜版本或复制 New API 中的旧倍率。

New API 的普通模型价格是全局配置，不是逐渠道定价。此选择规则采用一个渠道目标在 models.dev 中的官方价格作为该模型的全局价格，不改变实际请求的渠道路由；不同渠道实际成本仍可能不同。models.dev 未收录时不能推定官方价格，也不能将未更新的旧价格视为已对齐官方。

重定向目标不必出现在渠道的可请求模型列表或价格页面中。程序额外查询目标的现有计费配置，仅用于保护按次、表达式和任务插件计费，不作为价格来源。写入时校验待更新模型自身的版本，避免覆盖并发修改。

```json
{
  "aliases": {"my-gpt-5.2": "openai/gpt-5.2"},
  "exclude_models": ["manually-priced-model"]
}
```

自动同步会替换匹配模型的普通倍率；需要保留手动定价时应将模型加入 `exclude_models`。这里同步的是 models.dev 标注的美元/百万 token 定价，不是各中转渠道实际成交成本，不修改分组倍率或汇率。

## Model Status 渠道详情

模型卡片的状态标签下方提供查看图标，打开该分组、该模型的渠道状态列表。每个渠道分别展示总请求、成功、错误、成功率、状态时间线以及近期首字延迟和输出速度，沿用模型列表的时间窗口、阈值与错误忽略规则。

渠道下拉框自动从状态结果生成，无需输入名称。选择渠道后，模型列表和顶部汇总均只统计该渠道；模型详情仍展示该模型的全部渠道，方便比较。刷新按钮位于筛选控件下方，刷新后保留仍存在的渠道选择。

渠道明细包含当前启用的模型渠道（无请求时显示 0），也包含时间窗口内有请求的停用或已删除渠道。渠道明细不应用模型列表的低请求量隐藏阈值，确保各渠道统计之和与模型总量一致。接口仅公开渠道 ID、名称和统计数据，不返回密钥、地址或渠道配置。

## 测试

```sh
python3 -m unittest -v test_pricing_sync.py
python3 -m unittest -v test_model_status.py
node test_refresh.cjs
bash -n newapi.sh deploy_update.sh
```

安装 `playwright-core` 并指定 `CHROMIUM_PATH` 后，`node test_model_status.cjs` 检查 1440px 和 390px 的渠道筛选、汇总、详情弹窗、键盘操作、刷新恢复和布局，截图写入系统临时目录。

覆盖价格换算、配置保留、前缀清理、官方规范 ID 及精确 ID 优先级、链式重定向、仅 models.dev 定价及拒绝继承渠道价格、跨渠道官方价格候选选择和稳定优先级、`-free` 零价及非免费别名保护、并发版本校验、gzip 下载及解压后的大小限制、错误/来源零价/阶梯价格跳过、只读预览、实际 API 写入和核验、重复同步、访问令牌配置，以及页面初次加载/30 分钟轮询/错误恢复/手动刷新。
