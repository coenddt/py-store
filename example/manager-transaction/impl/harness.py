"""manager-transaction 场景 harness —— 真实库逐后端执行 T1/T2/T3 组用例。

复刻 course-platform/impl/harness.py（同构简化：无 probes、无 fn/asyncFn 计算列）。
设计约束不变：
  - Rust core Registry 进程级单例、无 reset → 每后端独立进程以 default 源复跑；
  - MongoDB 为语义基准(oracle)；SQL 后端带 oracle 对拍（parity 静默不一致判失败）;
  - 不可达后端 → available=false + skip_reason，绝不静默；
  - 本脚本只出证据，不修实现。

用法：
  python impl/harness.py --backend mongodb --out ../.out/mongodb.json
  python impl/harness.py --backend mysql    --out ../.out/mysql.json    --oracle ../.out/mongodb.json
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import checks

ROOT = Path(__file__).resolve().parent.parent

sys.path.insert(0, str(ROOT.parent.parent / "src"))  # py-store/src

from py_store import (  # noqa: E402
    executors,
    init,
    naming,
    permission,
    store,
    workflow,
)
from py_store import feedback as fb  # noqa: E402
from py_store import schema as sc  # noqa: E402

# 主场景表 + autoincrement 探针表（均有归档表；探针表 AutoOrder 由 checks.register_auto_schema 注册）
MAIN_TABLES = [
    "users",
    "products",
    "inventories",
    "orders",
    "order_items",
    "auto_orders",
]
ARCHIVE_TABLES = [f"{t}_deleted" for t in MAIN_TABLES]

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
    """把 schema.json 全部定义注册进 core schema 注册表"""
    for defn in load_schemas():
        sc.register(defn)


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
        for stmt in _ddl(kind) + _builtin_ddl(kind):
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
        for stmt in _ddl(kind) + _builtin_ddl(kind):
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
        for stmt in _ddl(kind) + _builtin_ddl(kind):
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


def _builtin_ddl(kind):
    """内建 schema（__workflowRun）建表语句——与业务表同一 DDL 生成器产出，零特判。

    前置 DROP IF EXISTS：e2e 库随业务表一起可重入重建（生产启用工作流时由
    ddl.generate(backend, ['__workflowRun']) 一次性建表，见 README「事务边界」）。
    """
    from py_store import ddl as ddl_mod

    stmts = [
        x.strip()
        for x in str(ddl_mod.generate(kind, ["__workflowRun"])).split("\n\n")
        if x.strip()
    ]
    table = "`__workflowRun`" if kind == "mysql" else '"__workflowRun"'
    return [f"DROP TABLE IF EXISTS {table}", *stmts]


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
    """按 seed.json 批次设 ctx 后逐行 insert 灌种子数据"""
    for batch in load_seed():
        permission.set_context(batch.get("ctx"))
        for row in batch["rows"]:
            await store.insert(batch["schema"], row)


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

        def _get(r, path):
            """按点分路径从行内逐段取嵌套 dict 值（sortBy 支持嵌套键）"""
            cur = r
            for seg in path.split("."):
                if not isinstance(cur, dict):
                    return None
                cur = cur.get(seg)
            return cur

        rows.sort(key=lambda r: tuple(_get(r, k) for k in sort_by))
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
        elif op == "set_ctx":
            permission.set_context(step.get("ctx"))
            result = None
        elif op == "register_workflow":
            result = workflow.register(step["defn"])
        elif op == "run_workflow":
            result = await store.run_workflow(
                step["name"], step.get("input"), dry_run=bool(step.get("dryRun"))
            )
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
    """unsupported 断言：mongo 基准支持；SQL 侧显式（err/events 任一非空）即过，静默通过即失败"""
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
            return False, "期望抛错但未抛错", True
        return _match_error(err, expect), f"实际错误: {err}", True
    if kind == "feedback":
        codes = _codes(events)
        ok = any(c == expect.get("code") for c in codes)
        return ok, f"事件 codes: {codes}", True
    if kind == "unsupported":
        ok, msg = _assert_unsupported(is_sql, err, events)
        return ok, msg, True
    return None, None, False


def _assert_run(h, expect, err):
    """run 文档断言：run_workflow 统一契约不抛错；error 键显式存在时严格相等
    （含 null——no-error-masking §二：成功态 error 必须为 null 的正向断言）"""
    if err is not None:
        return False, f"run_workflow 不应抛错（统一契约），实际: {err}"
    r = h.result or {}
    if r.get("status") != expect.get("status"):
        return False, (
            f"status={r.get('status')} 期望 {expect.get('status')}"
            f"（error={r.get('error')!r}）"
        )
    if "error" in expect and r.get("error") != expect["error"]:
        return False, f"error={r.get('error')!r} 期望 {expect['error']!r}"
    if "stepIndex" in expect and r.get("stepIndex") != expect["stepIndex"]:
        return False, f"stepIndex={r.get('stepIndex')} 期望 {expect['stepIndex']}"
    states = [st.get("state") for st in r.get("steps") or []]
    if "stepStates" in expect and states != expect["stepStates"]:
        return False, f"stepStates={states} 期望 {expect['stepStates']}"
    return True, f"run={r.get('status')} states={states}"


def _assert_result(h, kind, expect):
    """简单结果断言：count / exists / inserted / updated / removed（只看 h.result 单值）。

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
    """行集断言：期望行集缺省时回落 mongo oracle（SQL 侧无 oracle 时返回三态 ``None``=未验证）"""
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
    policy = step.get("sqlPolicy") or getattr(h, "case_policy", None) or "parity"
    err = h.error
    events = h.events

    ok, msg, handled = _assert_pre(kind, is_sql, err, events, expect)
    if handled:
        return ok, msg

    if kind == "run":
        return _assert_run(h, expect, err)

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
    h.driver = None  # setup 后填充（阶段4 T4 迁移用例执行 DDL 用）
    return await _run_backend_inner(kind, oracle)


async def _run_backend_inner(kind, oracle):
    """单后端执行体：连库建索引、注册 schema，逐 case reset→set_context→steps→断言，mongo 顺带产出 oracle"""
    h.events_all.clear()
    driver, conn = await setup_backend(kind)
    if driver is None:
        return {"backend": kind, "available": False, "skip_reason": conn, "results": []}
    h.driver = driver
    register_all()
    if kind != "mongodb":
        # 阶段3 建→读闭环：手工 DDL 建表后，执行引擎 ddl.generate 产的 CREATE INDEX
        # （unique 索引物理生效 → T3-02 重复键显式报错）
        from py_store import ddl as ddl_mod

        idx_stmts = [
            x
            for x in str(ddl_mod.generate(kind)).split("\n\n")
            if x.upper().lstrip().startswith(("CREATE INDEX", "CREATE UNIQUE INDEX"))
        ]
        if kind == "mysql":
            async with driver.acquire() as c:
                async with c.cursor() as cur:
                    for st in idx_stmts:
                        await cur.execute(st)
        else:
            for st in idx_stmts:
                await driver.execute(st)
            if kind == "sqlite":
                await driver.commit()
    if kind == "mongodb":
        # init 的 Mongo unique 索引构建对已有重复数据会失败（E11000 仅告警）→
        # 先清空集合再 init，保证索引在空集合上构建成功
        await reset(kind, driver)
    await init({"default": conn})
    cases = load_cases()
    case_oracle = oracle or {}
    results = []
    collected_oracle = {}
    try:
        for _, case in enumerate(cases):
            if case.get("backends") and kind not in case["backends"]:
                continue  # 限定后端子集的用例（T2-01/T2-02）在其他后端不计入结果
            reset_mode = case.get("reset", "seed")
            if reset_mode == "seed":
                await reset(kind, driver)
                await seed(kind, driver)
            permission.set_context(case.get("ctx"))
            h.case_policy = case.get("sqlPolicy")
            _saved_require = store.require_context()
            _saved_profile = sc.get_profile()
            sc.set_profile(case.get("profile") or "standard")
            steps_out = []
            case_oracle_steps = []
            try:
                for si, step in enumerate(case["steps"]):
                    if step["op"] == "raw":
                        # 裸 raw 步骤：直接调 checks 同名协程（自身执行操作与断言，复用 h.result）
                        before = len(h.events_all)
                        h.events = h.events_all[before:]
                        ok, msg = await getattr(checks, step["fn"])(h, step)
                        case_oracle_steps.append(None)
                    else:
                        result, err, events = await run_step(h, step)
                        h.result = result
                        h.error = err
                        h.events = events
                        oracle_rows = None
                        if kind == "mongodb":
                            if step.get("expect", {}).get("kind") == "rows":
                                oracle_rows = norm_rows(
                                    result, step.get("expect", {}).get("normalize")
                                )
                                case_oracle_steps.append(oracle_rows)
                            else:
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


# 进程级 helper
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
