"""course-platform 场景 harness —— 真实库逐后端执行 A~H 组矩阵。

设计约束：
  - Rust core Registry 为进程级单例、无 reset API → 每个后端在**独立进程**里以
    `default` 源复用同一套 schema/seed 运行（A~H 组）。联邦 I 组不走本场景。
  - MongoDB 为语义基准(orcacle)：先跑 mongodb 产出 oracle(每个 rows 步骤的规范化结果集)，
    再跑 SQL 后端比对（sqlPolicy=explicit-or-parity 时允许 Err/unsupported，静默不一致判失败）。
  - 不可达后端 → available=false + skip_reason，绝不静默。
  - 本脚本只出证据，不修实现。

用法：
  python impl/harness.py --backend mongodb --out ./.out/mongodb.json
  python impl/harness.py --backend mysql    --out ./.out/mysql.json    --oracle ./.out/mongodb.json
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import checks
import fns as fns_mod
import probes as probes_mod

ROOT = Path(__file__).resolve().parent.parent

sys.path.insert(0, str(ROOT.parent.parent / "src"))  # py_store/src

from py_store import (  # noqa: E402
    executors,
    init,
    naming,
    permission,
    store,
)
from py_store import feedback as fb  # noqa: E402
from py_store import schema as sc  # noqa: E402

# 主场景 + 探针的 reset 表/集合（探针表无归档 DDL，不参与删除）
MAIN_TABLES = [
    "users",
    "categories",
    "courses",
    "lessons",
    "enrollments",
    "reviews",
    "study_notes",
    "audit_logs",
    "probe_grades",
    "probe_holders",
    "probe_memos",
    "probe_notes",
    "probe_computes",
]
ARCHIVE_TABLES = [
    f"{t}_deleted"
    for t in [
        "users",
        "categories",
        "courses",
        "lessons",
        "enrollments",
        "reviews",
        "study_notes",
        "audit_logs",
    ]
]

MYSQL_URI = os.environ.get(
    "MYSQL_URI", "mysql://e2e:e2e123@127.0.0.1:3306/mongo_store_e2e?charset=utf8mb4"
)
PG_URI = os.environ.get(
    "PG_URI", "postgres://e2e:e2e123@127.0.0.1:5432/mongo_store_e2e"
)
MONGO_URI = os.environ.get("MONGO_URI", "mongodb://127.0.0.1:27017/mongo_store_e2e")


# ──────────────────────────────────────────────────────────── 装载 ──
def load_cases():
    """按文件名序聚合 cases/*.json 为全部用例清单"""
    cases = []
    for p in sorted((ROOT / "cases").glob("*.json")):
        cases.extend(json.loads(p.read_text(encoding="utf-8")))
    return cases


def load_seed():
    """读取 seed/seed.json 种子批次清单"""
    return json.loads((ROOT / "seed" / "seed.json").read_text(encoding="utf-8"))


def load_schemas():
    """读取 schema.json 主场景 schema 定义清单"""
    return json.loads((ROOT / "schema.json").read_text(encoding="utf-8"))


def register_all():
    """绑定计算列实现并注册主场景与探针 schema，再设置豁免角色清单（设计 §11.5）"""
    for defn in load_schemas():
        _apply_fns(defn)
        sc.register(defn)
    for defn in probes_mod.PROBES:
        _apply_fns(defn)
        sc.register(defn)
    # 清单化语义（设计 §11.5）：super_admin/admin 不再默认放行，
    # E-14 的三 ctx 全放行由显式豁免清单承载（判决 = 用户可见配置）
    sc.set_exempt_roles(["super_admin", "admin"])


def _apply_fns(defn):
    """把 defn.computes 里声明的 fn/asyncFn 计算列按 fnRef 绑到 fns_mod.FNS 实现"""
    for key, val in (defn.get("computes") or {}).items():
        if not (val.get("fn") or val.get("asyncFn")):
            continue  # lookup 计算列由引擎内联，无 Host fn 实现，跳过
        ref = val.get("fnRef") or key
        impl = fns_mod.FNS.get(ref)
        if impl is None:
            raise RuntimeError(f"计算列 {defn['name']}.{key} 缺少 FNS 实现 {ref}")
        if val.get("fn"):
            val["fn"] = impl
        if val.get("asyncFn"):
            val["asyncFn"] = impl


# ──────────────────────────────────────────────────────────── 后端 ──
def _parse_mysql_uri(uri):
    """解析 mysql:// URI 为 host/port/user/password/db 五项连接参数字典"""
    from urllib.parse import unquote, urlparse

    u = urlparse(uri)
    return {
        "host": u.hostname or "127.0.0.1",
        "port": u.port or 3306,
        "user": unquote(u.username or ""),
        "password": unquote(u.password or ""),
        "db": (u.path or "/").lstrip("/"),
    }


async def setup_backend(kind):
    """连接 + 建表，返回 (driver, conn) 与失败原因；不可达返回 (None, reason)。"""
    if kind == "sqlite":
        try:
            import aiosqlite
        except ImportError as e:
            return None, f"缺少 aiosqlite: {e}"
        db = await aiosqlite.connect(":memory:")
        for stmt in _ddl(kind):
            await db.execute(stmt)
        await db.commit()
        return db, executors.create_connection("sqlite", db)
    if kind == "mysql":
        try:
            import asyncmy
        except ImportError as e:
            return None, f"缺少 asyncmy: {e}"
        try:
            pool = await asyncio.wait_for(
                asyncmy.create_pool(
                    autocommit=True,
                    charset="utf8mb4",
                    **{k: v for k, v in _parse_mysql_uri(MYSQL_URI).items()},
                ),
                timeout=6,
            )
            async with pool.acquire() as c:
                async with c.cursor() as cur:
                    await cur.execute("SELECT 1")
        except Exception as e:
            return None, f"MySQL 不可达（{MYSQL_URI}）: {e}"
        for stmt in _ddl(kind):
            async with pool.acquire() as c:
                async with c.cursor() as cur:
                    await cur.execute(stmt)
        return pool, executors.create_connection("mysql", pool)
    if kind == "postgres":
        try:
            import asyncpg
        except ImportError as e:
            return None, f"缺少 asyncpg: {e}"
        try:
            pool = await asyncio.wait_for(
                asyncpg.create_pool(dsn=PG_URI, timeout=5), timeout=8
            )
            await pool.execute("SELECT 1")
        except Exception as e:
            return None, f"PostgreSQL 不可达（{PG_URI}）: {e}"
        for stmt in _ddl(kind):
            await pool.execute(stmt)
        return pool, executors.create_connection("postgres", pool)
    if kind == "mongodb":
        try:
            from pymongo import AsyncMongoClient
        except ImportError as e:
            return None, f"缺少 pymongo: {e}"
        client = AsyncMongoClient(MONGO_URI, serverSelectionTimeoutMS=3000)
        try:
            await client.admin.command({"ping": 1})
        except Exception as e:
            await client.close()
            return None, f"MongoDB 不可达（{MONGO_URI}）: {e}"
        db = client.get_default_database()
        return db, db
    raise RuntimeError(f"未知后端 {kind}")


def _ddl(kind):
    """读 ddl/<kind>.sql 并按分号拆成建表语句列表"""
    path = ROOT / "ddl" / f"{kind}.sql"
    return [s.strip() for s in path.read_text(encoding="utf-8").split(";") if s.strip()]


async def reset(kind, driver):
    """按后端方言清空全部主表与归档表（Mongo 清集合、SQL 走 DELETE）"""
    if kind == "mongodb":
        for c in MAIN_TABLES + ARCHIVE_TABLES:
            # Mongo 落库用物理集合名（core::naming camelCase）：按单点翻译后再清，否则旧物理集合残留
            await driver[naming.physical(c)].delete_many({})
        return
    if kind == "mysql":
        async with driver.acquire() as conn:
            async with conn.cursor() as cur:
                for t in list(ARCHIVE_TABLES) + list(MAIN_TABLES):
                    await cur.execute(f"DELETE FROM {t}")
        return
    for t in list(ARCHIVE_TABLES) + list(MAIN_TABLES):
        await driver.execute(f"DELETE FROM {t}")
    if kind == "sqlite":
        await driver.commit()


async def seed(kind, driver):
    """按 seed.json 批次灌数据：普通批次设 ctx 直接插，internal 批次走 run_as_internal"""
    for batch in load_seed():
        ctx = batch.get("ctx")

        async def _insert_rows(_batch=batch):
            """把单批次的 rows 逐行 insert 进对应 schema"""
            for row in _batch["rows"]:
                await store.insert(_batch["schema"], row)

        # ctx 三态与 node harness 的 withCtx 同构：{internal:true} → 内部上下文；
        # set_context 已收口可信标记（禁止请求侧注入 internal），内部批次必须走
        # run_as_internal，否则 PermissionError。
        if isinstance(ctx, dict) and ctx.get("internal"):
            await store.run_as_internal(_insert_rows)
        else:
            permission.set_context(ctx)
            await _insert_rows()


# ──────────────────────────────────────────────────────────── 断言 ──
def _deep_sort_value(v):
    """递归把「列表元素为 dict 且含 _id」的子数组按 _id 归一，保证关系子数组跨后端可比。"""
    if isinstance(v, dict):
        return {k: _deep_sort_value(x) for k, x in v.items()}
    if isinstance(v, list):
        out = [_deep_sort_value(x) for x in v]
        dlist = [x for x in out if isinstance(x, dict)]
        if dlist and len(dlist) == len(out) and all("_id" in x for x in dlist):
            out.sort(key=lambda x: x["_id"])
        return out
    return v


def norm_rows(rows, normalize):
    """结果行归一：去 ignore 字段、递归按 _id 排子数组，再按 sortBy 或 JSON 键序排序"""
    rows = [dict(r) for r in (rows or [])]
    ignore = (normalize or {}).get("ignore") or []
    if ignore:
        rows = [{k: v for k, v in r.items() if k not in ignore} for r in rows]
    rows = [_deep_sort_value(r) for r in rows]
    sort_by = (normalize or {}).get("sortBy")
    if sort_by:
        rows.sort(key=lambda r: tuple(r.get(k) for k in sort_by))
    else:
        rows.sort(key=lambda r: json.dumps(r, sort_keys=True, default=str))
    return rows


def _codes(events):
    """提取事件列表的 code 序列（feedback 断言用）"""
    return [e.get("code") for e in events]


async def run_step(h, step):
    """执行单个 op，返回 (result, error, events)"""
    before = len(h.events_all)
    op = step["op"]
    error = None
    result = None
    try:
        if op == "query":
            result = await h.store.query(step["gql"], step.get("params"))
        elif op == "query_one":
            result = await h.store.query_one(step["gql"], step.get("params"))
        elif op == "query_with_count":
            result = await h.store.query_with_count(step["gql"], step.get("params"))
        elif op == "count":
            result = await h.store.count(step["schema"], step.get("filter"))
        elif op == "exists":
            result = await h.store.exists(step["schema"], step["condition"])
        elif op == "insert":
            result = await h.store.insert(step["schema"], step["data"])
        elif op == "insert_many":
            result = await h.store.insert_many(step["schema"], step["rows"])
        elif op == "update":
            result = await h.store.update(
                step["schema"], step["condition"], step["data"]
            )
        elif op == "update_many":
            result = await h.store.update_many(
                step["schema"], step["condition"], step["data"]
            )
        elif op == "remove":
            result = await h.store.remove(step["schema"], step["condition"])
        elif op == "upsert":
            result = await h.store.upsert(
                step["schema"], step["condition"], step["data"]
            )
        elif op == "mutation":
            result = await h.store.mutation(step["schema"], step["data"])
        elif op == "set_flag":
            _set_flag(step["name"], step["value"])
            result = None
        else:
            raise RuntimeError(f"未知 op: {op}")
    except Exception as e:
        error = e
    events = h.events_all[before:]
    return result, error, events


def _set_flag(name, value):
    """按名切运行时开关（op=set_flag 用，目前仅支持 require_context）"""
    if name == "require_context":
        store.set_require_context(value)
    else:
        raise RuntimeError(f"未知开关 {name}")


def _assert_unsupported(is_sql, err, events):
    """unsupported 断言：Mongo 是基准，必然支持；SQL 必须 Err 或 feedback 二择一，否则静默判失败"""
    if not is_sql:
        return True, "mongo 基准支持"
    codes = _codes(events)
    if err is not None or any(c for c in codes):
        return (
            True,
            f"显式(err={type(err).__name__ if err else None}, events={codes})",
        )
    return False, "不可翻译却静默返回了结果（既无错误也无告警）"


def _assert_pre(kind, is_sql, err, events, expect):
    """前置断言：error / feedback / unsupported（不依赖执行结果）。

    命中返回 ``(ok, msg, True)``；非此三类返回 ``(None, None, False)`` 交回主流程。
    """
    if kind == "error":
        if err is None:
            return False, "期望抛错但未抛错"
        return _match_error(err, expect), f"实际错误: {err}", True
    if kind == "feedback":
        codes = _codes(events)
        ok = any(c == expect.get("code") for c in codes)
        return ok, f"事件 codes: {codes}", True
    if kind == "unsupported":
        ok, msg = _assert_unsupported(is_sql, err, events)
        return ok, msg, True
    return None, None, False


def _assert_result(h, kind, expect):
    """结果类断言：count / exists / inserted / updated / removed（只看 h.result 单值）。

    未命中任一类返回 ``(None, None)`` 交回主流程。
    """
    if kind == "count":
        return h.result == expect.get(
            "value"
        ), f"count={h.result} 期望 {expect.get('value')}"
    if kind == "exists":
        return bool(h.result) == bool(expect.get("value")), f"exists={h.result}"
    if kind == "inserted":
        ok = bool(h.result) and h.result.get("_id", "").startswith(expect["idPrefix"])
        if expect.get("hasTimestamps"):
            ok = (
                ok
                and isinstance(h.result.get("createdAt"), (int, float))
                and h.result.get("createdAt") > 0
            )
        return ok, f"insert 结果: {h.result}"
    if kind == "updated":
        val = (h.result or {}).get("modifiedCount")
        exp = expect.get("modifiedCount")
        return (val == exp) if exp is not None else True, f"modifiedCount={val}"
    if kind == "removed":
        return (
            (h.result or {}).get("deletedCount") == expect.get("deletedCount")
            and (h.result or {}).get("archivedCount") == expect.get("archivedCount")
        ), f"remove 结果: {h.result}"
    return None, None


def _case_status(steps_out):
    """用例三态：任一步 fail → fail；否则任一步未验证(``ok is None``) → skip；否则 pass。

    ``skip`` 不等于通过 —— 它表示该用例依赖 mongo oracle 而基准不可达，无法判定；
    报告与 pytest 判定都把「未验证」单列，不并入通过数（禁静默放行）。
    """
    if any(s["ok"] is False for s in steps_out):
        return "fail"
    if any(s["ok"] is None for s in steps_out):
        return "skip"
    return "pass"


def _assert_rows(h, expect, oracle_rows, is_sql):
    """rows / page：与 expect.rows 或 mongo oracle 比对（SQL 侧无 oracle 时返回三态 ``None``=未验证）"""
    expected = expect.get("rows")
    if expected is None:
        expected = oracle_rows
        if expected is None and is_sql:
            # 三态：None = 无法判定（基准不可达），不计失败、也不冒充通过
            return None, "缺少期望行集且 mongo oracle 不可达 → 未验证（不计失败）"
    if expected is None and not is_sql:
        return True, "mongo 基准（无显式期望，仅作 oracle）"
    act = norm_rows(h.result, expect.get("normalize"))
    exp = norm_rows(expected, expect.get("normalize"))
    if act == exp:
        return True, f"{len(act)} 行"
    return (
        False,
        f"行集不一致\n  实际: {json.dumps(act, ensure_ascii=False, default=str)}\n  期望: {json.dumps(exp, ensure_ascii=False, default=str)}",
    )


async def assert_step(h, step, oracle_rows):
    """返回 (ok, message)。is_sql 由 h.backend 判定；oracle_rows 来自 mongo 相同步骤。"""
    expect = step.get("expect") or {}
    if not expect.get("kind"):
        return True, "no assertion"
    kind = expect["kind"]
    is_sql = h.backend in ("mysql", "postgres", "sqlite")
    # sqlPolicy 支持 case 级声明（现状用例都写在 case 上）；step 级优先覆盖
    policy = step.get("sqlPolicy") or getattr(h, "case_policy", None) or "parity"
    err = h.error
    events = h.events

    ok, msg, handled = _assert_pre(kind, is_sql, err, events, expect)
    if handled:
        return ok, msg

    # 结果类断言（rows/count/exists/inserted/updated/removed）
    if err is not None:
        if is_sql and policy == "explicit-or-parity":
            return True, f"SQL 显式报错（{type(err).__name__}）可接受"
        return False, f"执行报错: {err}"

    if kind == "raw":
        fn = getattr(checks, expect["fn"])
        return await fn(h, expect)

    ok, msg = _assert_result(h, kind, expect)
    if ok is not None:
        return ok, msg

    if kind == "rows":
        return _assert_rows(h, expect, oracle_rows, is_sql)

    return False, f"未知断言 kind={kind}"


def _match_error(err, expect):
    """校验实际错误是否匹配期望：PermissionError 按 code/status 判，其余查 code 是否在消息里"""
    msg = str(err)
    code = expect.get("code")
    if code:
        if code == "ERR_PERMISSION" and isinstance(err, store.PermissionError):
            return True
        if isinstance(err, store.PermissionError) and expect.get("status"):
            return err.status == expect["status"]
        return code in msg
    return True


# ──────────────────────────────────────────────────────────── 执行 ──
async def run_backend(kind, oracle=None):
    """统一 feedback sink；对每个 case 执行 reset→set_context→steps→断言。"""
    fb.set_sink(h.events_all.append)
    h.backend = kind
    return await _run_backend_inner(kind, oracle)


async def _run_backend_inner(kind, oracle):
    """单后端执行体：连库、注册 schema，逐 case reset→set_context→steps→断言，mongo 顺带产出 oracle"""
    h.events_all.clear()
    driver, conn = await setup_backend(kind)
    if driver is None:
        return {"backend": kind, "available": False, "skip_reason": conn, "results": []}
    register_all()
    await init({"default": conn})
    cases = load_cases()
    case_oracle = oracle or {}
    results = []
    collected_oracle = {}
    try:
        for _, case in enumerate(cases):
            reset_mode = case.get("reset", "seed")
            if reset_mode == "seed":
                await reset(kind, driver)
                await seed(kind, driver)
            permission.set_context(case.get("ctx"))
            h.case_policy = case.get("sqlPolicy")  # case 级 sqlPolicy 透传给各 step
            # 快照开关，用例结束复原（E-13 会改 require_context）
            _saved_require = store.require_context()
            # 档位按用例声明切换（缺省 standard）；text2query 用例显式声明，结束复原
            _saved_profile = sc.get_profile()
            sc.set_profile(case.get("profile") or "standard")
            steps_out = []
            case_oracle_steps = []
            try:
                for si, step in enumerate(case["steps"]):
                    if step["op"] == "raw":
                        # raw 断言复用上一步的 h.result/h.error（自身不改动）
                        before = len(h.events_all)
                        h.events = h.events_all[before:]
                    else:
                        result, err, events = await run_step(h, step)
                        h.result = result
                        h.error = err
                        h.events = events
                    oracle_rows = None
                    if kind == "mongodb" and step["op"] != "raw":
                        if step.get("expect", {}).get("kind") == "rows":
                            oracle_rows = norm_rows(
                                result, step.get("expect", {}).get("normalize")
                            )
                            case_oracle_steps.append(oracle_rows)
                        else:
                            case_oracle_steps.append(None)
                    elif kind == "mongodb":
                        case_oracle_steps.append(None)
                    elif case_oracle and si < len(case_oracle.get(case["id"], [])):
                        oracle_rows = case_oracle[case["id"]][si]
                    ok, msg = await assert_step(h, step, oracle_rows)
                    steps_out.append(
                        {
                            "idx": si,
                            "ok": ok,
                            "note": msg,
                            "op": step["op"],
                            "expectKind": step.get("expect", {}).get("kind"),
                        }
                    )
            finally:
                store.set_require_context(_saved_require)
                sc.set_profile(_saved_profile)
            results.append(
                {
                    "id": case["id"],
                    "backend": kind,
                    "group": case.get("group"),
                    "status": _case_status(steps_out),
                    "steps": steps_out,
                }
            )
            if kind == "mongodb":
                collected_oracle[case["id"]] = case_oracle_steps
    finally:
        await teardown(kind, driver)
    out = {"backend": kind, "available": True, "skip_reason": None, "results": results}
    if kind == "mongodb":
        out["oracle"] = collected_oracle
    return out


async def teardown(kind, driver):
    """按后端类型关闭连接/驱动，失败静默（收尾不干扰结果）"""
    try:
        if kind == "mongodb":
            await driver.client.close()
        elif kind == "mysql":
            driver.close()
            await driver.wait_closed()
        elif kind == "postgres":
            await driver.close()
        elif kind == "sqlite":
            await driver.close()
    except Exception:
        pass


# 进程级 helper（raw 断言用）
h = type("H", (), {})()
h.store = store
h.events_all = []
fb.set_sink(h.events_all.append)


async def main():
    """命令行入口：跑指定后端全部用例，结果写 --out JSON，控制台打印通过数"""
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--oracle")
    args = ap.parse_args()

    oracle = None
    if args.oracle:
        oracle = json.loads(Path(args.oracle).read_text(encoding="utf-8"))
        oracle = oracle.get("oracle", {})
    result = await run_backend(args.backend, oracle)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(
        json.dumps(result, ensure_ascii=False, default=str, indent=1), encoding="utf-8"
    )
    print(
        f"[{args.backend}] 可用={result['available']} "
        f"通过={sum(1 for r in result['results'] if r['status'] == 'pass')}/"
        f"{len(result['results'])}"
        + (f"  skip={result['skip_reason']}" if not result["available"] else "")
    )


if __name__ == "__main__":
    asyncio.run(main())
