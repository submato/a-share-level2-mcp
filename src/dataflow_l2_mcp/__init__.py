"""Local DataFlow Level2 MCP server (stdio only)."""

import asyncio
import csv
import gzip
import json
import os
import shutil
from datetime import date, time
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal
from urllib.error import HTTPError

from dataflow_l2 import Level2, Level2Error
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


server = Server("dataflow-l2-mcp")
_PREVIEW_BYTES = 16 * 1024


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Summary(Arguments):
    days: Literal[1, 5, 23, 243] = 1

    @field_validator("days", mode="before")
    @classmethod
    def integer_days(cls, value):
        # Numeric Literal alone also matches True and 1.0.
        if type(value) is not int:
            raise ValueError("交易日数必须是整数")
        return value


class Preview(Arguments):
    limit: int = Field(default=5, ge=0, le=20, description="最多预览行数，0 只返回摘要，不限制下载量")


class Trades(Preview):
    export_csv: bool = Field(default=False, description="将免费样例的全部 100 行导出到本机")


Day = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
Clock = Annotated[str, Field(pattern=r"^[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{3})?$")]
Column = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[\w]+$")]


class History(Preview):
    symbol: str = Field(pattern=r"^[0-9]{6}\.(SH|SZ|BJ)$")
    start_date: Day
    end_date: Day
    channel: Literal["trades", "orders", "quotes"] = "trades"
    fields: list[Column] | None = Field(default=None, min_length=1, max_length=128)
    start_time: Clock | None = None
    end_time: Clock | None = None
    confirm_paid: bool = Field(default=False, description="可能扣流量。仅在用户同意本次完整查询后设为 true")

    @model_validator(mode="after")
    def validate_range(self):
        if date.fromisoformat(self.start_date) > date.fromisoformat(self.end_date):
            raise ValueError("日期倒序")
        lower = time.fromisoformat(self.start_time) if self.start_time else time.min
        upper = time.fromisoformat(self.end_time) if self.end_time else time.max
        if lower > upper or (self.fields and len(set(self.fields)) != len(self.fields)):
            raise ValueError("时间倒序或字段重复")
        return self


_PAID = "可能扣流量，须先征得用户本次同意并传 confirm_paid=true。limit 仅限制展示。"
_TOOLS = {
    "sample_summary": (Summary, "免费读取 600519.SH 在 2025 年的固定成交汇总，无需密钥。"),
    "sample_trades": (Trades, "免费预览 100 行真实成交样例，可选本地导出 CSV，无需密钥。"),
    "query_history": (History, "查询历史成交、委托或十档快照，返回摘要和有限预览。" + _PAID),
    "export_history": (History, "查询历史数据并导出完整 .csv.gz 到服务器本机。" + _PAID),
}


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        types.Tool(name=name, description=description, inputSchema=model.model_json_schema())
        for name, (model, description) in _TOOLS.items()
    ]


def _preview(rows, limit):
    preview = []
    budget = _PREVIEW_BYTES
    count = 0
    for row in rows:
        count += 1
        if count <= limit and budget > 0:
            budget -= len(json.dumps(row, ensure_ascii=False).encode()) + 2
            if budget >= 0:
                preview.append(row)
    return {"row_count": count, "preview": preview, "truncated": len(preview) < count}


def _export(*, rows=None, source=None):
    # Only the operator picks the directory. The caller cannot name or replace files.
    root = Path(os.getenv("LEVEL2_EXPORT_DIR") or Path.home() / "dataflow-l2-exports").expanduser()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    options = ({"mode": "wb", "suffix": ".csv.gz"} if source is not None else
               {"mode": "w", "suffix": ".csv", "encoding": "utf-8", "newline": ""})
    with NamedTemporaryFile(dir=root, prefix="level2-", delete=False, **options) as output:
        path = Path(output.name)
        try:
            if source is not None:
                with source.open("rb") as data:
                    shutil.copyfileobj(data, output)
            else:
                writer = csv.DictWriter(output, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
            output.flush()
        except Exception:
            output.close()
            path.unlink(missing_ok=True)
            raise
    return path.name


def _error(message):
    return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=message)])


def _run(name, args):
    if isinstance(args, Summary):
        return Level2(api_key="").sample(args.days)
    if isinstance(args, Trades):
        rows = Level2(api_key="").sample_trades()
        result = _preview(rows, args.limit)
        if args.export_csv:
            result["export_file"] = _export(rows=rows)
        return result

    if os.getenv("LEVEL2_ALLOW_PAID") != "1":
        return _error("历史查询和导出默认关闭，请联系本机操作者。")
    if not args.confirm_paid:
        return _error("未确认本次费用。请先征得用户同意，再传 confirm_paid=true。")
    if not os.getenv("LEVEL2_API_KEY"):
        return _error("本机未配置专用密钥。请由操作者在进程环境配置，勿在对话中发送。")

    path = Level2().download(**args.model_dump(exclude={"confirm_paid", "limit"}, exclude_none=True))
    if path is None:
        return {**_preview([], args.limit), "compressed_bytes": 0}
    with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as data:
        result = _preview(csv.DictReader(data, strict=True), args.limit)
    result["compressed_bytes"] = path.stat().st_size
    if name == "export_history":
        result["export_file"] = _export(source=path)
    return result


@server.call_tool(validate_input=False)
async def call_tool(name: str, arguments: dict):
    # Strict validation here avoids protocol error messages echoing invalid arguments.
    if name not in _TOOLS:
        return _error("未知工具。")
    try:
        args = _TOOLS[name][0].model_validate(arguments)
        result = await asyncio.to_thread(_run, name, args)
        if isinstance(result, types.CallToolResult):
            return result
        key = os.getenv("LEVEL2_API_KEY")
        if key and json.dumps(key, ensure_ascii=False)[1:-1] in json.dumps(result, ensure_ascii=False):
            return _error("结果包含敏感内容，已停止返回。")
        return result
    except ValidationError:
        return _error("参数无效，请核对工具列出的参数、日期、时间、字段、预览行数与布尔值。")
    except (HTTPError, Level2Error) as exc:
        status = exc.code if isinstance(exc, HTTPError) else exc.status
        if type(status) is int and 100 <= status <= 599:
            return _error(f"数据服务返回 HTTP {status}，请检查服务可用性与权限，勿自动重试收费操作。")
        return _error("数据服务响应无效。")
    except Exception:
        return _error("操作失败，请检查网络、数据格式和本地目录权限。历史请求可能已扣流量。")


async def _serve():
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def main():
    asyncio.run(_serve())
