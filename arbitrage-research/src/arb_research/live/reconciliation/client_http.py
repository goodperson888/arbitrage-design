"""Loopback-only file import, catalog and frozen comparison requests."""
import json
import sqlite3
from urllib.parse import parse_qs, unquote

from .client_contract import MAX_FILE

PREFIX = '/api/live-comparison/clients'


def _send(handler, value, status=200, name=None):
    body = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',',':')).encode()
    headers = {'Content-Disposition': f'attachment; filename="{name}"'} if name else None
    handler._send(body,'application/json; charset=utf-8',status,headers=headers)


def handle(handler, service, url=None):
    route = url.path if url else handler.path
    if not route.startswith(PREFIX):
        return False
    if not handler._local_request():
        return True
    if handler.client_address[0] not in ('127.0.0.1','::1'):
        _send(handler,dict(error='仅允许纸上运行机本机操作'),403)
        return True
    try:
        if url is not None:
            if route == PREFIX and not url.query:
                _send(handler,service.library.catalog())
                return True
            if route != PREFIX+'/query':
                raise ValueError('不支持的客户对照读取')
            args = parse_qs(url.query,keep_blank_values=True,max_num_fields=7)
            if set(args)-{'clientId','instanceId','from','to','status','page','pageSize'} or any(len(v)!=1 for v in args.values()):
                raise ValueError('每次仅允许一个客户和一个实例')
            body = {k:v[0] for k,v in args.items()}
            if not all(body.get(k,'1').isascii() and body.get(k,'1').isdigit() for k in ('page','pageSize')):
                raise ValueError('分页参数无效')
        else:
            if route not in (PREFIX+'/import', PREFIX+'/alias', PREFIX+'/export'):
                raise ValueError('不支持的客户对照操作')
            if handler.headers.get_content_type() != 'application/json' or handler.headers.get('Transfer-Encoding'):
                raise ValueError('仅接受原始 JSON 文件')
            length = handler.headers.get('Content-Length','')
            if not length.isdecimal() or not 0 < int(length) <= (MAX_FILE if route.endswith('/import') else 32768):
                raise ValueError('请求大小无效，单个对照包上限 16 MiB')
            raw = handler.rfile.read(int(length))
            if len(raw) != int(length):
                raise ValueError('对照文件未完整接收')
            if route.endswith('/import'):
                alias = unquote(handler.headers.get('X-Client-Alias',''),errors='strict')
                _send(handler,service.library.ingest(raw,alias))
                return True
            body = json.loads(raw.decode('utf-8'))
            if not isinstance(body,dict):
                raise ValueError('客户对照参数无效')
            if route.endswith('/alias'):
                if set(body) != {'clientId','alias'}:
                    raise ValueError('修改别名仅接受客户和别名')
                _send(handler,service.library.rename(body['clientId'],body['alias']))
                return True
            if (set(body)-{'clientId','instanceId','revision','from','to','status','ids'} or
                    type(body.get('revision')) is not int or not isinstance(body.get('ids',[]),list)):
                raise ValueError('客户导出需要已选实例与当前资料版本，请刷新后重试')
        result = service.read(body.get('clientId'),body.get('instanceId'),date_from=body.get('from',''),
            date_to=body.get('to',''),status=body.get('status',''),page=int(body.get('page','1')),
            page_size=int(body.get('pageSize','30')),export=url is None,ids=body.get('ids',[]),revision=body.get('revision'))
        if url is None:
            _send(handler,result[0],name=result[1])
        else:
            _send(handler,result)
    except (UnicodeError,json.JSONDecodeError,TypeError,KeyError,AttributeError,RecursionError,OverflowError,ArithmeticError):
        _send(handler,dict(error='客户对照包或请求结构无效，请检查版本和文件完整性'),400)
    except ValueError as exc:
        _send(handler,dict(error=str(exc) if str(exc)[:1] and '\u4e00'<=str(exc)[0]<='\u9fff' else '客户对照参数无效'),400)
    except (OSError, sqlite3.Error):
        _send(handler,dict(error='本机客户对照库暂不可用，未更改交易账本'),503)
    return True
