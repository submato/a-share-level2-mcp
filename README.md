# A 股 Level2 MCP 服务

通过官方 Python `mcp` SDK 的 stdio 协议，把免费成交样例和历史数据查询接到本地 AI 客户端。默认只能免费试读。历史明细可以留在本机，模型只收到有限预览和摘要。不是实时行情推送，也不启动 HTTP 服务。

[查看数据说明、覆盖范围和计费规则](https://level2.dataflowserver.org/products/level2/api/?utm_source=github&utm_medium=repository&utm_campaign=level2_2026_q4&utm_content=a-share-level2-mcp) · [Python SDK](https://github.com/submato/a-share-level2-python)

## 安装与接入

需要 Python 3.11+。在独立虚拟环境中从 GitHub 一次安装两个包：

```sh
python -m venv .venv
.venv/bin/python -m pip install \
  'dataflow-l2[paid] @ git+https://github.com/submato/a-share-level2-python.git' \
  'dataflow-l2-mcp @ git+https://github.com/submato/a-share-level2-mcp.git'
```

二者发布到 PyPI 后，安装命令可简化为 `.venv/bin/python -m pip install dataflow-l2-mcp`。依赖 `dataflow-l2[paid]`、`mcp` 和 `pydantic`；付费下载用 cryptography，预览不依赖 pandas。安装依赖不会自动开启收费。

在支持 stdio 的客户端中添加配置，替换命令为虚拟环境中可执行文件的**绝对路径**，无需填写密钥：

```json
{
  "mcpServers": {
    "dataflow-l2": {
      "command": "/absolute/path/to/.venv/bin/dataflow-l2-mcp",
      "args": []
    }
  }
}
```

也可用虚拟环境的 Python 加参数 `-m dataflow_l2_mcp`。命令直接启动后等待 MCP 消息，不是交互式终端。

## 免费试读

代码采用 MIT 许可，行情数据不在此许可范围内。免费样本为贵州茅台 2025-12-31 的前 100 行成交，`price` 除以 10000 得到元，`time` 格式为 HHMMSSmmm。

先试一句：“用 `sample_summary` 看 5 个交易日汇总，再用 `sample_trades` 只展示 3 行。不要查询收费明细。”

- `sample_summary`：`{"days":5}`，返回 `600519.SH` 在 2025 年的固定成交汇总。`days` 可选 1、5、23、243，默认 1。
- `sample_trades`：`{"limit":3,"export_csv":true}`，从[免费 CSV](https://level2.dataflowserver.org/products/level2/api/sample/trades.csv) 读取 100 条真实成交，预览 3 条，并把全部 100 条另存为 CSV。默认不导出。线上样例不可用时工具报错，不会用假数据替换，也不会转入付费查询。

## 历史查询和导出

`query_history` 只返回摘要与预览；`export_history` 还会将完整 `.csv.gz` 复制到本机。两者使用相同参数和保护条件：

1. 操作者在 **MCP 服务进程环境**中显式设置 `LEVEL2_ALLOW_PAID=1`，并经客户端的安全环境注入功能提供 `LEVEL2_API_KEY`。只有密钥、没有开关也不会发起查询。不要把密钥写入仓库、对话或工具参数。
2. 每次调用前确认股票、日期、字段、时段和费用风险，经用户同意后才传 JSON 布尔值 `confirm_paid: true`。省略、数字 `1`、字符串 `"true"` 都会被拒绝，命中缓存也必须重新确认。服务只能检查调用参数，不能识别同意是否来自本人；请在客户端开启逐次人工审批，关闭自动批准。

下面的参数故意保留 `false`，直接调用不会产生收费请求：

```json
{
  "symbol": "600519.SH",
  "start_date": "2025-01-02",
  "end_date": "2025-01-02",
  "channel": "trades",
  "fields": ["time", "price"],
  "start_time": "09:30:00",
  "end_time": "09:30:59.999",
  "limit": 5,
  "confirm_paid": false
}
```

`channel` 可选 `trades`（逐笔成交，默认）、`orders`（逐笔委托）、`quotes`（十档行情快照）。`fields` 和时间可省略。可用字段和日期以服务端为准。

**`limit` 不限制下载量和计费。** 样例和历史明细默认展示 5 行，最多 20 行，预览按约 16 KiB 的 JSON 预算截断；`0` 仅返回摘要。结果包含 `row_count`、`preview`、`truncated`，历史明细另含 `compressed_bytes`。统计总行数需要顺序读取完整压缩文件，建议从短时段开始。取消或超时不代表请求未计费，请勿自动重试。

默认导出目录是 MCP 服务所在机器的 `~/dataflow-l2-exports/`，操作者可通过 `LEVEL2_EXPORT_DIR` 覆盖。工具不接受路径，成功后只返回随机生成的 `export_file` 文件名，空结果不创建文件。下载缓存保存在 `~/.cache/dataflow-l2/`；同密钥、地址和完整查询可复用缓存。导出和缓存均可直接读取，务必使用私有目录。模型仍会接收预览内容，不希望传递明细时将 `limit` 设为 `0`。

## 从本地 wheel 测试

在本仓库根目录执行，假设同级已有 Python SDK 源码。两个发行包独立构建，测试使用本地 SDK wheel，无需发布或真实密钥：

```sh
(cd ../a-share-level2-python && uv build --out-dir dist)
uv venv --python 3.12
uv build --out-dir dist
uv pip install ../a-share-level2-python/dist/*.whl dist/*.whl
.venv/bin/python -m unittest discover -s tests -v
```

测试覆盖离线数据、收费拦截、导出、错误脱敏和官方 MCP 客户端的 stdio 握手。

发布维护者：先发布兼容的 `dataflow-l2`，再在 PyPI 为 `dataflow-l2-mcp` 配置 GitHub Trusted Publisher（`submato/a-share-level2-mcp`，工作流 `publish.yml`，环境 `pypi`）。为 GitHub 环境设置审批人，更新版本后在默认分支手动运行。发布工作流安装正常发行依赖并测试，只有上传任务可申请 OIDC 令牌。
