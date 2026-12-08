"""Bounded localhost HTTP adapters; never accept arbitrary filesystem paths."""
from __future__ import annotations

import json
import os
from urllib.parse import parse_qs

from ...platform_io import open_regular
from .common import strict_json

PREFIX = "/api/data-hub"


def send(handler, value, status=200):
    handler._send(json.dumps(value, ensure_ascii=False, allow_nan=False).encode(), "application/json", status)


def get(handler, hub, url):
    if url.path not in {PREFIX, PREFIX + "/records", PREFIX + "/download"}:
        return False
    if not handler._local_request():
        return True
    try:
        args = parse_qs(url.query, keep_blank_values=True, max_num_fields=6)
        if any(len(values) != 1 for values in args.values()):
            raise ValueError("归集参数不能重复")
        value = lambda name, default="": args.get(name, [default])[0]
        if url.path == PREFIX:
            if args:
                raise ValueError("状态接口不接受额外参数")
            send(handler, hub.state())
        elif url.path.endswith("/records"):
            if set(args) - {"source", "search", "sizing", "page", "pageSize"}:
                raise ValueError("只支持来源、策略、金额方式和分页条件")
            send(handler, hub.query(source=value("source"), search=value("search"), sizing=value("sizing"),
                                    page=int(value("page", "1")), page_size=int(value("pageSize", "30"))))
        else:
            if set(args) != {"id"}:
                raise ValueError("下载需要已完成的导出标识")
            path = hub.download(value("id"))
            with os.fdopen(open_regular(path, os.O_RDONLY), "rb") as handle:
                handler.send_response(200)
                handler.send_header("Content-Type", "application/zip")
                handler.send_header("Content-Length", str(os.fstat(handle.fileno()).st_size))
                handler.send_header("Content-Disposition", f'attachment; filename="ArbData-{value("id")[:8]}.arbdata.zip"')
                handler.send_header("Cache-Control", "no-store")
                handler.send_header("X-Content-Type-Options", "nosniff")
                handler.end_headers()
                while block := handle.read(1024 * 1024):
                    handler.wfile.write(block)
    except (ValueError, TypeError) as exc:
        send(handler, dict(error=str(exc)), 400)
    except OSError as exc:
        if not isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            send(handler, dict(error=f"归集文件读取失败：{exc}"), 500)
    return True


def post(handler, hub):
    actions = {"export", "upload", "import", "cancel", "undo", "materialize", "source", "discard"}
    if handler.path not in {PREFIX + "/" + name for name in actions}:
        return False
    if not handler._local_request():
        return True
    action = handler.path.rsplit("/", 1)[-1]
    try:
        if handler.headers.get("Transfer-Encoding"):
            raise ValueError("上传需要明确文件长度")
        length = int(handler.headers.get("Content-Length", "0"))
        if action == "upload":
            if handler.headers.get_content_type() != "application/octet-stream":
                raise ValueError("请在页面选择ArbData数据包上传")
            handler.connection.settimeout(30)
            result = hub.upload(handler.rfile, length)
        else:
            if handler.headers.get_content_type() != "application/json" or not 0 < length <= 8192:
                raise ValueError("归集操作需要不超过8KiB的JSON参数")
            body = strict_json(handler.rfile.read(length))
            expected = dict(import_="previewId", cancel="jobId", undo="packageId", materialize="sourceId", source="label", discard="previewId")
            key = expected.get("import_" if action == "import" else action)
            if action != "export" and (not isinstance(body, dict) or set(body) != {key}):
                raise ValueError("归集操作参数无效")
            if action == "export":
                result = hub.export(body)
            elif action == "import":
                result = hub.confirm(body[key])
            else:
                result = getattr(hub, action)(body[key])
        send(handler, result, 202 if action in {"export", "upload", "import", "materialize", "cancel"} else 200)
    except RuntimeError as exc:
        send(handler, dict(error=str(exc)), 409)
    except (ValueError, TypeError, UnicodeError) as exc:
        handler.close_connection = True
        send(handler, dict(error=str(exc)), 400)
    except OSError as exc:
        handler.close_connection = True
        send(handler, dict(error=f"归集读写失败：{exc}"), 500)
    return True
