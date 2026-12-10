"""
PK／UNIQUE／索引／CHECK 複製的回歸測試。

守的是 2026-12 之前的缺口：clone 只建欄位，hrm_1111 的 218 張表有 214 張沒有任何索引，
效能量不準（LEAVE_DATA 逐人整表掃描），也沒有 PK／UNIQUE／CHECK 擋住重複或不合法的寫入。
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


def idx(name, keys, *, type=2, unique=False, pk=False, uq=False, includes=(), filter=None,
        ignore_dup=False):
    return {'name': name, 'type': type, 'type_desc': {1: 'CLUSTERED', 2: 'NONCLUSTERED'}.get(type, 'XML'),
            'is_unique': unique or pk or uq, 'is_primary_key': pk, 'is_unique_constraint': uq,
            'ignore_dup_key': ignore_dup, 'filter': filter,
            'keys': [(k[0], k[1]) if isinstance(k, tuple) else (k, False) for k in keys],
            'includes': list(includes)}


# ---- DDL 組裝 ----
B = ce.build_index_ddl
eq("叢集 PK", B('LEAVE_DATA', idx('PK_LEAVE_DATA', ['emp_no', 'leave_date'], type=1, pk=True)),
   'ALTER TABLE [LEAVE_DATA] ADD CONSTRAINT [PK_LEAVE_DATA] PRIMARY KEY CLUSTERED ([emp_no] ASC, [leave_date] ASC)')
eq("約束名稱被占用時不命名",
   B('LEAVE_DATA', idx('PK_LEAVE_DATA', ['emp_no'], type=1, pk=True), named=False),
   'ALTER TABLE [LEAVE_DATA] ADD PRIMARY KEY CLUSTERED ([emp_no] ASC)')
eq("已有叢集索引時改非叢集",
   B('T', idx('PK_T', ['id'], type=1, pk=True), clustered=False),
   'ALTER TABLE [T] ADD CONSTRAINT [PK_T] PRIMARY KEY NONCLUSTERED ([id] ASC)')
eq("UNIQUE 約束", B('T', idx('UQ_T', ['code'], uq=True)),
   'ALTER TABLE [T] ADD CONSTRAINT [UQ_T] UNIQUE NONCLUSTERED ([code] ASC)')
eq("一般索引含 DESC、INCLUDE、篩選條件",
   B('T', idx('IX_T', ['emp_no', ('ym', True)], includes=['amt'], filter='([status]=(1))')),
   'CREATE NONCLUSTERED INDEX [IX_T] ON [T] ([emp_no] ASC, [ym] DESC) INCLUDE ([amt]) WHERE ([status]=(1))')
eq("唯一索引 + IGNORE_DUP_KEY",
   B('T', idx('UX_T', ['a'], unique=True, ignore_dup=True)),
   'CREATE UNIQUE NONCLUSTERED INDEX [UX_T] ON [T] ([a] ASC) WITH (IGNORE_DUP_KEY = ON)')
eq("名稱中的 ] 要跳脫", B('a]b', idx('IX]1', ['c]d'])),
   'CREATE NONCLUSTERED INDEX [IX]]1] ON [a]]b] ([c]]d] ASC)')

eq("CHECK 預設 WITH CHECK",
   ce.build_check_ddl('T', {'name': 'CK_T', 'definition': '([amt]>=(0))', 'is_not_trusted': False}),
   'ALTER TABLE [T] WITH CHECK ADD CONSTRAINT [CK_T] CHECK ([amt]>=(0))')
eq("來源 NOCHECK 就照樣 NOCHECK、可不命名",
   ce.build_check_ddl('T', {'name': 'CK_T', 'definition': '([a]=(1))', 'is_not_trusted': True}, named=False),
   'ALTER TABLE [T] WITH NOCHECK ADD CHECK ([a]=(1))')


# ---- 等價判斷：以欄位，不以名稱 ----
# hrm_1111 上 HRM 手動建的 IX_LEAVE_DATA_EMP_DATE (emp_no, leave_date)
hrm_manual = idx('IX_LEAVE_DATA_EMP_DATE', ['emp_no', 'leave_date'])
E = ce.index_equivalent
eq("同欄位非唯一索引：名稱不同也算等價", E(idx('IX_SRC', ['emp_no', 'leave_date']), hrm_manual), True)
eq("來源是 PK：非唯一索引不能取代", E(idx('PK', ['emp_no', 'leave_date'], type=1, pk=True), hrm_manual), False)
eq("來源是 UNIQUE：非唯一索引不能取代", E(idx('UX', ['emp_no', 'leave_date'], unique=True), hrm_manual), False)
eq("唯一索引可取代非唯一", E(hrm_manual, idx('UX', ['emp_no', 'leave_date'], unique=True)), True)
eq("欄位順序不同不等價", E(idx('IX', ['leave_date', 'emp_no']), hrm_manual), False)
eq("排序方向不同不等價", E(idx('IX', ['emp_no', ('leave_date', True)]), hrm_manual), False)
eq("前綴不等價", E(idx('IX', ['emp_no']), hrm_manual), False)
eq("INCLUDE 沒涵蓋不等價", E(idx('IX', ['emp_no', 'leave_date'], includes=['hours']), hrm_manual), False)
eq("INCLUDE 已涵蓋就等價",
   E(idx('IX', ['emp_no'], includes=['x']), idx('IX2', ['emp_no'], includes=['x', 'y'])), True)
eq("篩選條件不同不等價", E(idx('IX', ['emp_no', 'leave_date'], filter='([a]=(1))'), hrm_manual), False)
eq("篩選條件只差空白大小寫仍等價",
   E(idx('IX', ['a'], filter='([A] = (1))'), idx('IX2', ['a'], filter='([a]=(1))')), True)

src = [idx('PK_LEAVE_DATA', ['emp_no', 'leave_date', 'seq'], type=1, pk=True),
       idx('IX_SRC_EMP_DATE', ['emp_no', 'leave_date']),
       idx('XML_IX', ['doc'], type=3)]
eq("只補缺的、略過非 rowstore",
   [i['name'] for i in ce.missing_indexes(src, [hrm_manual])], ['PK_LEAVE_DATA'])
eq("CHECK 以定義判斷",
   [c['name'] for c in ce.missing_checks(
       [{'name': 'CK_A', 'definition': '([a]>(0))'}, {'name': 'CK_B', 'definition': '([b]>(0))'}],
       [{'name': 'other_name', 'definition': '([a] > (0))'}])], ['CK_B'])


# ---- 從 sys.indexes／sys.index_columns 組回定義 ----
class _Res(list):
    pass

class SysEngine:
    """依查詢內容回傳 sys.indexes 或 sys.index_columns 的假資料。"""
    def __init__(self, idx_rows, col_rows): self.idx_rows, self.col_rows = idx_rows, col_rows
    def connect(self): return self
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def exec_driver_sql(self, q):
        return _Res(self.col_rows if 'sys.index_columns' in q else self.idx_rows)

eng = SysEngine(
    # index_id, name, type, type_desc, is_unique, is_pk, is_uq, ignore_dup, filter
    [(2, 'IX_A', 2, 'NONCLUSTERED', 0, 0, 0, 0, None),
     (1, 'PK_A', 1, 'CLUSTERED',    1, 1, 0, 0, None)],
    # index_id, col, key_ordinal, is_desc, is_included
    [(1, 'id', 1, 0, 0),
     (2, 'emp_no', 1, 0, 0), (2, 'ym', 2, 1, 0), (2, 'amt', 0, 0, 1),
     (2, 'part_col', 0, 0, 0)])
got = ce.fetch_index_defs(eng, 'A')
eq("叢集排最前面", [i['name'] for i in got], ['PK_A', 'IX_A'])
eq("鍵欄位依序、DESC、INCLUDE，分割欄位不算", (got[1]['keys'], got[1]['includes']),
   ([('emp_no', False), ('ym', True)], ['amt']))


# ---- 建立流程：單項失敗不中止，名稱被占用改自動命名 ----
class ApplyConn:
    def __init__(self, eng): self.eng = eng
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def exec_driver_sql(self, q):
        if q.startswith("SELECT OBJECT_ID"):
            class R:
                def __init__(s, v): s.v = v
                def scalar(s): return s.v
            return R(1 if any(n in q for n in self.eng.taken) else None)
        self.eng.sent.append(q)
        if any(bad in q for bad in self.eng.fail_on):
            raise RuntimeError("Msg 1505 duplicate key")

class ApplyEngine:
    def __init__(self, taken=(), fail_on=()):
        self.sent, self.taken, self.fail_on = [], taken, fail_on
    def connect(self): return ApplyConn(self)
    def begin(self): return ApplyConn(self)

orig = ce.fetch_index_defs
ce.fetch_index_defs = lambda e, t: (
    [idx('PK_A', ['id'], type=1, pk=True), idx('UQ_A', ['code'], uq=True), idx('IX_A', ['emp_no'])]
    if e == 'SRC' else [])
try:
    tgt = ApplyEngine(taken=['UQ_A'], fail_on=['PRIMARY KEY'])
    failures = []
    ce.create_target_indexes('SRC', tgt, 'A', failures)
    eq("PK 失敗後 UNIQUE 與索引照建", len(tgt.sent), 3)
    eq("UNIQUE 名稱被占用改自動命名", tgt.sent[1], 'ALTER TABLE [A] ADD UNIQUE NONCLUSTERED ([code] ASC)')
    eq("失敗項目進入彙總", len(failures) == 1 and 'PRIMARY KEY [PK_A]' in failures[0], True)
finally:
    ce.fetch_index_defs = orig


if fails:
    print("\n".join(f"❌ {f}" for f in fails))
    sys.exit(1)
print("✅ all assertions passed")
