"""accessKeys 双端对拍脚本（py 侧）

契约（执行文档 03 §4.4）：
  - ``FIXTURE_JSON`` 与 node 侧 ``nodejs-store/scripts/parity_access.js`` **逐字节一致**；
  - 每脚本打印单行 JSON：``{"results": [ {name, ok, value|error}, ... ]}``；
  - 行为用例走内存后端（同一 fixture 数据），方言用例只输出 core 计划中的 SQL/参数。

运行：``PYTHONPATH=src LOCAL_CORE=1 python scripts/parity_access.py``
"""

import asyncio
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from py_store import datasource as _ds  # noqa: E402
from py_store import init, store  # noqa: E402
from py_store import permission as perm  # noqa: E402
from py_store import schema as _sc  # noqa: E402
from py_store.memory import connect  # noqa: E402
from py_store.schema import get_core  # noqa: E402

FIXTURE_JSON = r"""
{
  "schemas": [
    {
      "defn": {
        "name": "AkItem",
        "collection": "ak_items",
        "idPrefix": "ak_",
        "timestamps": false,
        "fields": {
          "satCode": {"type": "string"},
          "title": {"type": "string"},
          "tags": {"type": "array"},
          "createdBy": {"type": "string"}
        },
        "relations": {},
        "accessKeys": {
          "satCode": {"read": "satsRead", "write": "satsWrite", "bypassRoles": ["admin"]},
          "tags": {"read": "tagsRead", "write": "tagsWrite"}
        }
      },
      "rows": [
        {"_id": "ak_r1", "satCode": "GEO", "title": "a", "tags": ["x"], "createdBy": "u1"},
        {"_id": "ak_r2", "satCode": "LEO", "title": "b", "tags": ["x", "y"], "createdBy": "u2"},
        {"_id": "ak_r3", "satCode": "MARS", "title": "c", "tags": ["y"], "createdBy": "u1"}
      ]
    },
    {
      "defn": {
        "name": "AkOwned",
        "collection": "ak_owned",
        "idPrefix": "ako_",
        "timestamps": false,
        "read": ["creator"],
        "fields": {
          "satCode": {"type": "string"},
          "title": {"type": "string"},
          "createdBy": {"type": "string"}
        },
        "relations": {},
        "accessKeys": {
          "satCode": {"read": "satsRead", "write": "satsWrite", "bypassRoles": ["admin"]}
        }
      },
      "rows": [
        {"_id": "ako_1", "satCode": "GEO", "title": "o1", "createdBy": "u1"},
        {"_id": "ako_2", "satCode": "GEO", "title": "o2", "createdBy": "u2"},
        {"_id": "ako_3", "satCode": "MARS", "title": "o3", "createdBy": "u1"}
      ]
    }
  ],
  "cases": [
    {"name": "read_single_hit", "op": "query", "ctx": {"userId": "u1", "roles": ["viewer"], "satsRead": ["GEO", "LEO"], "tagsRead": ["x"]}, "gql": "AkItem{ _id }"},
    {"name": "read_single_miss", "op": "query", "ctx": {"userId": "u1", "roles": ["viewer"], "satsRead": ["MARS"], "tagsRead": ["x", "y"]}, "gql": "AkItem{ _id }"},
    {"name": "read_array_partial", "op": "query", "ctx": {"userId": "u1", "roles": ["viewer"], "satsRead": ["GEO", "LEO"], "tagsRead": ["y"]}, "gql": "AkItem{ _id }"},
    {"name": "write_scalar_deny", "op": "insert", "ctx": {"userId": "u1", "roles": ["viewer"], "satsWrite": ["GEO", "LEO"], "tagsWrite": ["x"]}, "data": {"_id": "ak_w1", "satCode": "MARS", "title": "n", "tags": ["x"]}},
    {"name": "write_array_not_subset", "op": "insert", "ctx": {"userId": "u1", "roles": ["viewer"], "satsWrite": ["GEO", "LEO"], "tagsWrite": ["x"]}, "data": {"_id": "ak_w2", "satCode": "GEO", "title": "n", "tags": ["x", "z"]}},
    {"name": "write_subset_ok", "op": "insert", "ctx": {"userId": "u1", "roles": ["viewer"], "satsWrite": ["GEO", "LEO"], "tagsWrite": ["x"]}, "data": {"_id": "ak_w3", "satCode": "GEO", "title": "n", "tags": ["x"]}},
    {"name": "bypass_read", "op": "query", "ctx": {"userId": "u1", "roles": ["admin"]}, "gql": "AkOwned{ _id }"},
    {"name": "missing_key_read_error", "op": "query", "ctx": {"userId": "u1", "roles": ["viewer"], "tagsRead": ["x"]}, "gql": "AkItem{ _id }"},
    {"name": "empty_list_read_empty", "op": "query", "ctx": {"userId": "u1", "roles": ["viewer"], "satsRead": [], "tagsRead": ["x"]}, "gql": "AkItem{ _id }"},
    {"name": "owner_and_access", "op": "query", "ctx": {"userId": "u1", "roles": ["viewer"], "satsRead": ["GEO"], "tagsRead": ["x"]}, "gql": "AkOwned{ _id }"},
    {"name": "dialect_mysql_overlaps", "op": "sql", "backend": "mysql"},
    {"name": "dialect_pg_overlaps", "op": "sql", "backend": "postgres"},
    {"name": "dialect_sqlite_overlaps", "op": "sql", "backend": "sqlite"}
  ]
}
"""

# 方言用例的固定命令：数组字段 `$in`（accessKeys 清单 → 交集命中）
_SQL_CMD = {
    "kind": "find",
    "collection": "ak_items",
    "filter": {"tags": {"$in": ["GEO", "LEO"]}},
    "projection": {"_id": 1},
}


def _run(coro):
    """同步驱动协程的薄包装（asyncio.run）"""
    return asyncio.run(coro)


def _sort_rows(rows):
    """结果行按 _id 排序，保证跨端对拍行序可比"""
    return sorted(rows, key=lambda r: r["_id"])


def _sql_fragment(backend):
    """用 core 方言翻译 _SQL_CMD，返回首条语句的 {text, params}（方言用例对拍载荷）"""
    plan = get_core().dialect_translate(backend, _SQL_CMD)
    stmt = plan["stmts"][0]
    return {"text": stmt["text"], "params": stmt["params"]}


def _execute(case, fixture):
    """执行单条用例：方言用例只出 SQL 片段，query/insert 返回结果（异常转 error 文案）"""
    op = case["op"]
    if op == "sql":
        return {
            "name": case["name"],
            "ok": True,
            "value": _sql_fragment(case["backend"]),
        }
    perm.set_context(case.get("ctx"))
    try:
        if op == "query":
            rows = _run(store.query(case["gql"]))
            return {"name": case["name"], "ok": True, "value": _sort_rows(rows)}
        if op == "insert":
            row = _run(store.insert(case["gql"], case["data"]))
            # 只回归显式 _id（两端 ID 生成策略不同，不参与对拍）
            return {"name": case["name"], "ok": True, "value": {"_id": row["_id"]}}
        raise ValueError(f"未知 op: {op}")
    except Exception as e:
        return {"name": case["name"], "ok": False, "error": str(e)}
    finally:
        perm.set_context(None)


def main():
    """对拍入口：初始化内存后端、注册 schema、灌种子，逐用例执行并打印单行 JSON 结果"""
    fixture = json.loads(FIXTURE_JSON)
    _run(init(connect({"database": "akdb", "store": {}})))
    for entry in fixture["schemas"]:
        _sc.register(entry["defn"])

    async def _seed():
        """按 fixture 把各 schema 的 rows 逐行插入内存库"""
        for entry in fixture["schemas"]:
            for row in entry["rows"]:
                await store.insert(entry["defn"]["name"], row)

    _run(_seed())

    results = []
    for case in fixture["cases"]:
        # insert 用例的 gql 字段复用为 schema 名
        if case["op"] == "insert":
            case["gql"] = "AkItem"
        results.append(_execute(case, fixture))

    _ds.set_connections({})
    print(json.dumps({"results": results}, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
