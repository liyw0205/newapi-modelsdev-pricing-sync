# New API models.dev Pricing Sync

复用现有 `new-api-model-status` Python 容器，在每天北京时间 04:00 同步 models.dev 的常规 token 定价。不是 New API 原生插件，不修改 New API 核心代码，也不增加独立容器。

## 范围

- 仅更新 New API 已配置渠道中的模型，按官方供应商和完整模型 ID 精确匹配。
- 同步输入、输出、缓存读取和缓存写入倍率，保留其他配置以及分组倍率。
- 按次计费、表达式计费、任务插件、阶梯价格、非文本输出、零输入价格和未匹配模型保持原样，不猜别名或价格。
- 调用 `GET/PATCH /api/option/model_pricing`，使用版本校验避免覆盖并发修改，写入后核验保存结果。
- 更新前保存价格快照；断网或错误时保留现有价格，失败后延迟重试。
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

配置中的 `providers` 可限制供应商，`exclude_models` 可排除手动管理的模型。`aliases` 必须显式指定 `供应商/完整模型ID`，程序不自动去前后缀、不模糊匹配。别名或供应商配置需要自行确认真实模型与价格一致。

```json
{
  "aliases": {"my-gpt-5.2": "openai/gpt-5.2"},
  "exclude_models": ["manually-priced-model"]
}
```

自动同步会替换匹配模型的普通倍率；需要保留手动定价时应将模型加入 `exclude_models`。这里同步的是 models.dev 标注的美元/百万 token 定价，不是各中转渠道实际成交成本，不修改分组倍率或汇率。

## 测试

```sh
python3 -m unittest -v test_pricing_sync.py
node test_refresh.cjs
bash -n newapi.sh deploy_update.sh
```

覆盖价格换算、配置保留、错误/零价/阶梯价格跳过、并发冲突、只读预览、实际 API 写入和核验、重复同步、访问令牌配置，以及页面初次加载/30 分钟轮询/错误恢复/手动刷新。
