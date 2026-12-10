"""
target 資料庫不存在時的建庫流程（ensure_target_database）回歸測試。

不連真的 SQL Server：以假 engine 模擬 master 上 DB_ID／HAS_PERMS_BY_NAME 的結果，
檢查「已存在 / 拒絕 / 權限不足 / 確認建立 / 建立時被拒」各分支。
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import logging
logging.getLogger("DB_Replicator").setLevel(logging.CRITICAL)

import clone_engine as ce

fails = []
def eq(label, got, want):
    if got != want:
        fails.append(f"{label}\n   got : {got!r}\n   want: {want!r}")


class FakeErr(Exception):
    pass


class FakeConn:
    def __init__(self, eng): self.eng = eng
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def exec_driver_sql(self, sql, params=None):
        self.eng.executed.append(sql)
        if sql.startswith("CREATE DATABASE") and self.eng.create_error:
            raise self.eng.create_error
        return self
    def fetchone(self):
        return self.eng.row


class FakeEngine:
    def __init__(self, row, create_error=None):
        self.row, self.create_error, self.executed = row, create_error, []
    def connect(self): return FakeConn(self)
    def dispose(self): pass


def run(row, *, confirm_answer=True, auto=False, create_error=None, src_collation="Chinese_Taiwan_Stroke_BIN"):
    eng = FakeEngine(row, create_error)
    asked = []
    orig_create, orig_fetch = ce.create_engine, ce.fetch_collations
    ce.create_engine = lambda url, **kw: eng
    ce.fetch_collations = lambda e: (src_collation, "x")
    try:
        ok = ce.ensure_target_database(
            object(), {'server': 's', 'database': 'hrm_1209', 'uid': 'dev', 'pwd': 'p'},
            lambda cfg: cfg['database'], auto_create=auto,
            confirm=lambda prompt: asked.append(prompt) or confirm_answer,
        )
    finally:
        ce.create_engine, ce.fetch_collations = orig_create, orig_fetch
    creates = [s for s in eng.executed if s.startswith("CREATE DATABASE")]
    return ok, creates, asked


SQL = "CREATE DATABASE [hrm_1209] COLLATE Chinese_Taiwan_Stroke_BIN"

eq("SQL 組裝", ce.build_create_database_sql("hrm_1209", "Chinese_Taiwan_Stroke_BIN"), SQL)
eq("名稱含 ]", ce.quote_ident("a]b"), "[a]]b]")
try:
    ce.build_create_database_sql("x", "Bad; DROP")
    fails.append("不合法 collation 應拋 ValueError")
except ValueError:
    pass

eq("已存在：不詢問不建立", run((5, 1)), (True, [], []))

ok, creates, asked = run((None, 1), confirm_answer=False)
eq("拒絕：回 False、未建立", (ok, creates), (False, []))
eq("拒絕：提示含 SQL", SQL in asked[0], True)

eq("確認：建立", run((None, 1))[:2], (True, [SQL]))
eq("--create-target-db：不詢問直接建立", run((None, 1), auto=True), (True, [SQL], []))
eq("無建庫權限：不詢問、不建立", run((None, 0)), (False, [], []))

perm = FakeErr(262, b"CREATE DATABASE permission denied in database 'master'.")
eq("建立時被拒：回 False", run((None, 1), create_error=perm)[0], False)
eq("262 判定", ce.is_permission_error(perm), True)

eq("讀不到來源 collation：不建立", run((None, 1), src_collation=None)[:2], (False, []))

dba = "\n".join(ce.build_dba_instructions("hrm_1209", "Chinese_Taiwan_Stroke_BIN", "dev"))
for frag in (SQL, "CREATE USER [dev] FOR LOGIN [dev]", "ALTER SERVER ROLE dbcreator ADD MEMBER [dev]"):
    eq(f"DBA 指引含 {frag}", frag in dba, True)

if fails:
    print("FAIL\n" + "\n".join(fails))
    sys.exit(1)
print("OK")
