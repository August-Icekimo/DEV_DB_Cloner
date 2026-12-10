"""
clone_engine.py — DB fetch, DDL preprocessing, and clone execution.
No Textual dependency.
"""
import re
import os
import urllib.parse
import logging
from contextlib import contextmanager
from datetime import datetime
from typing import List, Dict, Optional

from sqlalchemy import create_engine, inspect

from config_manager import config_mgr

logger = logging.getLogger("DB_Replicator")

_DATE_STR             = datetime.now().strftime('%Y%m%d')
RETRY_SCRIPT_FILENAME = f"{_DATE_STR}_Clone_Retry.sql"


# ---------------------------------------------------------------------------
# Object list fetchers
# ---------------------------------------------------------------------------

def fetch_all_views(engine) -> List[str]:
    insp = inspect(engine)
    return sorted(insp.get_view_names())

def fetch_all_sps(engine) -> List[str]:
    query = "SELECT name FROM sys.objects WHERE type = 'P' AND is_ms_shipped = 0 ORDER BY name"
    with engine.connect() as conn:
        return [row[0] for row in conn.exec_driver_sql(query)]

def fetch_all_functions(engine) -> List[str]:
    query = "SELECT name FROM sys.objects WHERE type IN ('FN', 'IF', 'TF') AND is_ms_shipped = 0 ORDER BY name"
    with engine.connect() as conn:
        return [row[0] for row in conn.exec_driver_sql(query)]

def fetch_all_triggers(engine) -> List[str]:
    query = "SELECT name FROM sys.triggers WHERE is_ms_shipped = 0 ORDER BY name"
    with engine.connect() as conn:
        return [row[0] for row in conn.exec_driver_sql(query)]


# ---------------------------------------------------------------------------
# Table schema creation
# ---------------------------------------------------------------------------

_COLUMN_QUERY = """
    SELECT c.name, tp.name, c.max_length, c.precision, c.scale, c.is_nullable,
           dc.definition, c.collation_name,
           CAST(ic.seed_value AS nvarchar(40)), CAST(ic.increment_value AS nvarchar(40))
    FROM sys.columns c
    JOIN sys.types tp ON c.user_type_id = tp.user_type_id
    LEFT JOIN sys.default_constraints dc
           ON dc.parent_object_id = c.object_id AND dc.parent_column_id = c.column_id
    LEFT JOIN sys.identity_columns ic
           ON ic.object_id = c.object_id AND ic.column_id = c.column_id
    WHERE c.object_id = OBJECT_ID('{table}')
    ORDER BY c.column_id
"""


def fetch_column_defs(engine, table_name: str) -> List[tuple]:
    """
    回傳 [(name, type_name, max_length, precision, scale, is_nullable, default_def, collation,
           identity_seed, identity_increment), ...]。
    default_def 是 sys.default_constraints.definition 原文（已帶括號，如 '((0))'），
    沒有 DEFAULT 時為 None。collation 是 sys.columns.collation_name，非字串欄位為 None。
    identity_seed／identity_increment 是 sys.identity_columns 的值轉成的整數字串
    （原型別是 sql_variant，pymssql 讀不好），非 IDENTITY 欄位兩者皆為 None。
    表不存在時回傳空 list。
    """
    query = _COLUMN_QUERY.format(table=table_name.replace("'", "''"))
    with engine.connect() as conn:
        return [tuple(row) for row in conn.exec_driver_sql(query)]


def render_column_type(type_name, max_length, precision, scale) -> str:
    """
    把 sys.columns 的原始欄位資訊組成 T-SQL 型別字串。

    varchar/char 長度照抄來源，不放寬：讀取端已在來源 CAST 成 nvarchar，target 欄位
    又沿用來源 collation，寫回去的位元組數與來源相同。舊版放寬 2x 會把 char(10)
    建成 char(20)，值被多補空白。
    """
    t = type_name.lower()
    if t in ('varchar', 'char'):
        if max_length == -1:
            return f"{type_name}(MAX)"
        return f"{type_name}({max_length})"
    if t in ('varbinary', 'binary'):
        return f"{type_name}(MAX)" if max_length == -1 else f"{type_name}({max_length})"
    if t in ('nvarchar', 'nchar'):
        return f"{type_name}(MAX)" if max_length == -1 else f"{type_name}({max_length // 2})"
    if t in ('decimal', 'numeric'):
        return f"{type_name}({precision},{scale})"
    if t in ('datetime2', 'datetimeoffset', 'time'):
        return f"{type_name}({scale})"
    return type_name


_ANSI_TEXT_TYPES = {'char', 'varchar', 'text'}


def build_select_list(rows: List[tuple]) -> str:
    """
    組出搬資料用的 SELECT 欄位清單：char／varchar／text 在 source 端 CAST 成 nvarchar。

    pymssql wheel 內建的 FreeTDS 不看欄位 collation，varchar 一律以 Latin1 解碼——
    cp950 的「陳婉玲」(0xB3AFB0FBACC2) 會讀成 '³¯°û¬Â'。target 是 Latin1 時以 N'' 寫回
    剛好還原同樣位元組（hrm_0907 的現象），target 是中文 collation 時就被轉成亂碼。
    改 tds_version 無效，charset='CP950' 又會讓 nvarchar 讀成空字串；交給 SQL Server 依
    來源 collation 轉成 nvarchar，就完全不經過驅動程式的編碼處理。
    欄位別名維持原名，篩選條件裡的 ORDER BY 照常可用。沒有欄位資訊時退回 *。
    """
    if not rows:
        return "*"
    cols = []
    for col_name, type_name, max_length, *_ in rows:
        safe_col = f"[{col_name.replace(']', ']]')}]"
        if type_name.lower() in _ANSI_TEXT_TYPES:
            size = "MAX" if max_length == -1 or max_length > 4000 or type_name.lower() == 'text' else max_length
            cols.append(f"CAST({safe_col} AS nvarchar({size})) AS {safe_col}")
        else:
            cols.append(safe_col)
    return ", ".join(cols)


def render_default_clause(default_def) -> str:
    """
    組出欄位定義後面的 DEFAULT 子句（含前導空白），沒有 DEFAULT 時回傳空字串。

    definition 本身已帶括號，原樣使用不再包一層。約束名稱交給 SQL Server 自動命名：
    約束名稱在 schema 內必須唯一，沿用來源名稱一旦撞到 target 殘留物件，CREATE TABLE
    會失敗並連同 DROP 一起 rollback，整張表就退回沒有 DEFAULT 的舊結構。
    """
    return f" DEFAULT {default_def}" if default_def else ""


_COLLATABLE_TYPES = {'char', 'varchar', 'text', 'nchar', 'nvarchar', 'ntext'}
_COLLATION_NAME   = re.compile(r'^\w+$')


def render_collate_clause(type_name, collation) -> str:
    """
    組出字串欄位型別後面的 COLLATE 子句（含前導空白），其餘情況回傳空字串。

    一定要逐欄寫出來源的 collation：不寫就套用 target 資料庫預設值，而測試容器的預設是
    SQL_Latin1_General_CP1_CI_AS——varchar 中文會變 ???，或 Big5 位元組被當 Latin1 解讀。
    collation 名稱直接拼進 DDL，只接受識別字字元。
    """
    if not collation or type_name.lower() not in _COLLATABLE_TYPES:
        return ""
    if not _COLLATION_NAME.match(collation):
        raise ValueError(f"不合法的 collation 名稱：{collation!r}")
    return f" COLLATE {collation}"


_IDENTITY_VALUE = re.compile(r'^-?\d+$')


def column_identity(row) -> Optional[tuple]:
    """
    取出欄位的 (seed, increment)，非 IDENTITY 欄位回傳 None。
    舊格式的 8 欄 tuple（沒有 identity 資訊）一律視為非 IDENTITY。
    """
    seed, incr = (tuple(row[8:10]) + (None, None))[:2]
    if seed is None or incr is None:
        return None
    seed, incr = str(seed).strip(), str(incr).strip()
    if not (_IDENTITY_VALUE.match(seed) and _IDENTITY_VALUE.match(incr)):
        raise ValueError(f"不合法的 IDENTITY 值：({seed!r}, {incr!r})")
    return seed, incr


def render_identity_clause(row) -> str:
    """
    組出欄位型別後面的 IDENTITY 子句（含前導空白），非 IDENTITY 欄位回傳空字串。

    v1.3.x 刻意不帶 IDENTITY 以便直接 INSERT 來源值，結果 target 全庫沒有任何 IDENTITY，
    之後省略該欄的 INSERT 全部 Msg 515（2026-10 hrm_0907 SYS_TRANS_LOG.seq_no）。
    現在照帶，搬資料時改以 SET IDENTITY_INSERT ON 寫入來源值。
    """
    ident = column_identity(row)
    return f" IDENTITY({ident[0]},{ident[1]})" if ident else ""


def identity_column(rows: List[tuple]) -> Optional[str]:
    """回傳表上的 IDENTITY 欄位名稱（SQL Server 每張表最多一個），沒有時回傳 None。"""
    for row in rows:
        if column_identity(row):
            return row[0]
    return None


def _comparable_default(default_def) -> str:
    return ''.join(default_def.split()).lower() if default_def else ''


def _comparable(type_str: str) -> str:
    """decimal 與 numeric 在 SQL Server 是同義詞，比對時視為相同。"""
    return type_str.lower().replace(' ', '').replace('numeric(', 'decimal(')


def diff_target_schema(src_engine, tgt_engine, table_name: str) -> List[str]:
    """
    比對 target 既有結構與 source 應有的結構，回傳不符項目的描述清單。
    空 list 代表相符（或其中一邊查不到欄位，無從比對）。
    """
    src_cols = fetch_column_defs(src_engine, table_name)
    tgt_cols = fetch_column_defs(tgt_engine, table_name)
    if not src_cols or not tgt_cols:
        return []

    tgt_map = {col[0]: col for col in tgt_cols}
    issues  = []
    for src_col in src_cols:
        col_name, type_name, max_length, precision, scale, _, src_default, src_coll = src_col[:8]
        tgt_col = tgt_map.pop(col_name, None)
        if tgt_col is None:
            issues.append(f"[{col_name}] target 缺少此欄位")
            continue
        expected = render_column_type(type_name, max_length, precision, scale)
        actual   = render_column_type(*tgt_col[1:5])
        if _comparable(expected) != _comparable(actual):
            issues.append(f"[{col_name}] 應為 {expected}，target 實際為 {actual}")
        tgt_default = tgt_col[6]
        if src_default and _comparable_default(src_default) != _comparable_default(tgt_default):
            if tgt_default:
                issues.append(f"[{col_name}] DEFAULT 應為 {src_default}，target 實際為 {tgt_default}")
            else:
                issues.append(f"[{col_name}] target 缺少 DEFAULT {src_default}")
        tgt_coll = tgt_col[7]
        if src_coll and (tgt_coll or '').lower() != src_coll.lower():
            issues.append(f"[{col_name}] COLLATE 應為 {src_coll}，target 實際為 {tgt_coll}")
        src_ident, tgt_ident = column_identity(src_col), column_identity(tgt_col)
        if src_ident != tgt_ident:
            if not tgt_ident:
                issues.append(f"[{col_name}] target 缺少 IDENTITY({src_ident[0]},{src_ident[1]})")
            elif not src_ident:
                issues.append(f"[{col_name}] target 多出 IDENTITY（source 不是 IDENTITY 欄位）")
            else:
                issues.append(f"[{col_name}] 應為 IDENTITY({src_ident[0]},{src_ident[1]})，"
                              f"target 實際為 IDENTITY({tgt_ident[0]},{tgt_ident[1]})")
    for extra in tgt_map:
        issues.append(f"[{extra}] target 多出此欄位（source 沒有）")
    return issues


def _report_schema_diff(src_engine, tgt_engine, table_name: str,
                        mismatches: Optional[List[str]]) -> None:
    """
    沿用 target 既有表時才呼叫——把型別／DEFAULT／COLLATE／IDENTITY 不符，以及缺少的
    PK／UNIQUE／索引／CHECK 大聲寫進 log 並彙總給呼叫端。
    """
    issues = []
    for label, diff in (("結構", diff_target_schema), ("PK／索引／CHECK", diff_target_indexes)):
        try:
            issues += diff(src_engine, tgt_engine, table_name)
        except Exception as e:
            logger.warning(f"  ⚠️ 無法比對 [{table_name}] 的 target {label}：{e}")
    if not issues:
        return
    logger.error(f"  🚨 [{table_name}] target 結構與 source 不符，且本次不會被修正：")
    for issue in issues:
        logger.error(f"       - {issue}")
    if mismatches is not None:
        mismatches.append(f"{table_name}：" + "；".join(issues))


def build_create_table_ddl(table_name: str, rows: List[tuple]) -> str:
    """依 fetch_column_defs 的結果組出 target 的 CREATE TABLE（型別 + COLLATE + IDENTITY + NULL + DEFAULT）。"""
    safe_id  = table_name.replace("]", "]]")
    col_defs = []
    for row in rows:
        col_name, type_name, max_length, precision, scale, is_nullable, default_def, collation = row[:8]
        col_type    = render_column_type(type_name, max_length, precision, scale)
        col_type   += render_collate_clause(type_name, collation)
        col_type   += render_identity_clause(row)
        null_clause = "NULL" if is_nullable else "NOT NULL"
        safe_col    = col_name.replace("]", "]]")
        col_defs.append(f"    [{safe_col}] {col_type} {null_clause}{render_default_clause(default_def)}")
    return f"CREATE TABLE [{safe_id}] (\n" + ",\n".join(col_defs) + "\n)"


def create_target_table_from_source(src_engine, tgt_engine, table_name: str,
                                    mismatches: Optional[List[str]] = None,
                                    rebuilt: Optional[set] = None) -> bool:
    """
    Query sys.columns on source and CREATE the table on target with correct types,
    column collations, IDENTITY(seed, increment) and DEFAULT constraints.
    IDENTITY 欄位的來源值由呼叫端以 identity_insert() 包住寫入。

    退回 TRUNCATE 或 pandas 建表時，target 的結構是舊的——v1.3.0 之前的版本是交給
    pandas 依 DataFrame dtype 推導建表的，decimal 會被建成 FLOAT，TRUNCATE 也洗不掉。
    因此這兩條路徑都會比對並回報結構差異，不符項目 append 到 mismatches。

    依 source 重建成功的表會加進 rebuilt（呼叫端據此在搬完資料後補建 PK／索引／CHECK；
    沿用舊表的只回報缺少的項目，不動它）。

    Returns True on success, False on failure.
    """
    safe_str = table_name.replace("'", "''")
    safe_id  = table_name.replace("]", "]]")

    try:
        rows = fetch_column_defs(src_engine, table_name)
        if not rows:
            logger.warning(f"  ⚠️ 無法從 source 取得 {table_name} 的欄位資訊，將由 pandas 自動建立結構")
            return False

        create_ddl = build_create_table_ddl(table_name, rows)
        drop_ddl   = f"IF OBJECT_ID('{safe_str}', 'U') IS NOT NULL DROP TABLE [{safe_id}]"

        try:
            with tgt_engine.begin() as conn:
                conn.exec_driver_sql(drop_ddl)
                conn.exec_driver_sql(create_ddl)
            logger.info(f"  ✅ 已依 source schema 建立 [{table_name}]（{len(rows)} 欄）")
            if rebuilt is not None:
                rebuilt.add(table_name)
            return True
        except Exception as drop_err:
            logger.warning(f"  ⚠️ 無法重建 {table_name}（{drop_err}），改用 TRUNCATE 保留現有 schema")
            try:
                with tgt_engine.begin() as conn:
                    conn.exec_driver_sql(f"TRUNCATE TABLE [{safe_id}]")
                logger.info(f"  ✅ 已 TRUNCATE [{table_name}]，將複製數值")
                _report_schema_diff(src_engine, tgt_engine, table_name, mismatches)
                return True
            except Exception as trunc_err:
                logger.warning(f"  ⚠️ TRUNCATE {table_name} 失敗：{trunc_err}，將由 pandas 自動建立結構")
                _report_schema_diff(src_engine, tgt_engine, table_name, mismatches)
                return False

    except Exception as e:
        logger.warning(f"  ⚠️ 預建 {table_name} schema 失敗：{e}，將由 pandas 自動建立結構")
        return False


def _identity_target_name(table_name: str) -> str:
    """DBCC CHECKIDENT 的表名參數是字串常值，[..] 包起後再跳脫單引號。"""
    return "[" + table_name.replace("]", "]]") + "]"


@contextmanager
def identity_insert(engine, table_name: str):
    """
    提供一條寫入 target 用的 Connection；表上有 IDENTITY 欄位時，期間 IDENTITY_INSERT 為 ON。

    IDENTITY_INSERT 是 session 層級設定，一定要跟 pandas to_sql 用同一條連線——交給 engine
    的話 pandas 會從 pool 另拿一條，設定不在那條上，INSERT 會 Msg 544。設定不受 COMMIT
    影響，所以呼叫端可以每個 chunk commit 一次，不必整張表包成一個大交易。
    結束時關掉 IDENTITY_INSERT（同一 session 只能有一張表是 ON），再 DBCC CHECKIDENT RESEED，
    讓之後省略該欄的 INSERT 從已複製資料的最大值往後編號。

    是否 ON 依 target 實際結構判斷：沿用舊表（TRUNCATE 路徑）時 target 可能沒有 IDENTITY，
    此時對它 SET IDENTITY_INSERT 會直接失敗。
    """
    with engine.connect() as conn:
        tgt_ident = identity_column(fetch_column_defs(engine, table_name))
        target    = _identity_target_name(table_name)
        if tgt_ident:
            conn.exec_driver_sql(f"SET IDENTITY_INSERT {target} ON")
            conn.commit()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            if tgt_ident:
                conn.exec_driver_sql(f"SET IDENTITY_INSERT {target} OFF")
                conn.commit()
        if tgt_ident:
            safe_lit = target.replace("'", "''")
            conn.exec_driver_sql(f"DBCC CHECKIDENT (N'{safe_lit}', RESEED) WITH NO_INFOMSGS")
            conn.commit()
            logger.info(f"  ✅ [{table_name}].[{tgt_ident}] IDENTITY 已 RESEED，之後的自動編號接續已複製的資料")


# ---------------------------------------------------------------------------
# PK / UNIQUE / 索引 / CHECK
# ---------------------------------------------------------------------------
# 2026-12 之前只建欄位，clone 出來的表幾乎沒有任何索引：效能量不準（逐人整表掃描），
# 也沒有 PK／UNIQUE／CHECK 擋住重複或不合法的寫入。現在搬完資料後補建：
#   - 只帶一般 rowstore 索引（叢集／非叢集）；停用、hypothetical 的不帶，統計資訊不帶
#   - 篩選只複製部分資料時，子集合的 PK／UNIQUE 照樣成立
#   - 外鍵（FK）不帶：篩選後子表會參照到不存在的父資料

_INDEX_QUERY = """
    SELECT i.index_id, i.name, i.type, i.type_desc, i.is_unique, i.is_primary_key,
           i.is_unique_constraint, i.ignore_dup_key, i.filter_definition
    FROM sys.indexes i
    WHERE i.object_id = OBJECT_ID('{table}') AND i.type > 0
      AND i.is_disabled = 0 AND i.is_hypothetical = 0
    ORDER BY i.index_id
"""

_INDEX_COLUMN_QUERY = """
    SELECT ic.index_id, c.name, ic.key_ordinal, ic.is_descending_key, ic.is_included_column
    FROM sys.index_columns ic
    JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id
    WHERE ic.object_id = OBJECT_ID('{table}')
    ORDER BY ic.index_id, ic.key_ordinal, ic.index_column_id
"""

_CHECK_QUERY = """
    SELECT name, definition, is_not_trusted
    FROM sys.check_constraints
    WHERE parent_object_id = OBJECT_ID('{table}') AND is_disabled = 0
    ORDER BY name
"""

# sys.indexes.type：1 = CLUSTERED、2 = NONCLUSTERED。XML／空間／columnstore 不支援，只記 log。
_ROWSTORE_TYPES = (1, 2)


def fetch_index_defs(engine, table_name: str) -> List[dict]:
    """
    回傳表上啟用中的索引（含 PK、UNIQUE 約束），每個是 dict：
      name, type（1 叢集／2 非叢集／其他）, type_desc, is_unique, is_primary_key,
      is_unique_constraint, ignore_dup_key, filter（filter_definition 或 None）,
      keys [(欄名, is_desc), ...]（依 key_ordinal）, includes [欄名, ...]
    叢集索引排最前面：先建叢集，非叢集才不用跟著重建。
    """
    safe = table_name.replace("'", "''")
    with engine.connect() as conn:
        idx_rows = list(conn.exec_driver_sql(_INDEX_QUERY.format(table=safe)))
        col_rows = list(conn.exec_driver_sql(_INDEX_COLUMN_QUERY.format(table=safe)))

    indexes = {}
    for (index_id, name, itype, type_desc, is_unique, is_pk, is_uq,
         ignore_dup, filter_def) in idx_rows:
        indexes[index_id] = {
            'name': name, 'type': itype, 'type_desc': type_desc,
            'is_unique': bool(is_unique), 'is_primary_key': bool(is_pk),
            'is_unique_constraint': bool(is_uq), 'ignore_dup_key': bool(ignore_dup),
            'filter': filter_def or None, 'keys': [], 'includes': [],
        }
    for index_id, col_name, key_ordinal, is_desc, is_included in col_rows:
        idx = indexes.get(index_id)
        if idx is None:
            continue
        if is_included:
            idx['includes'].append(col_name)
        elif key_ordinal:
            idx['keys'].append((col_name, bool(is_desc)))
        # key_ordinal = 0 且非 INCLUDE：分割欄位，不屬於索引定義
    return sorted(indexes.values(), key=lambda i: (i['type'] != 1, not i['is_primary_key']))


def fetch_check_defs(engine, table_name: str) -> List[dict]:
    """回傳啟用中的 CHECK 約束：[{name, definition, is_not_trusted}, ...]。"""
    safe = table_name.replace("'", "''")
    with engine.connect() as conn:
        return [{'name': n, 'definition': d, 'is_not_trusted': bool(nt)}
                for n, d, nt in conn.exec_driver_sql(_CHECK_QUERY.format(table=safe))]


def _q(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def _norm_sql(text) -> str:
    """比對 filter／CHECK 定義用：去掉空白與大小寫差異。"""
    return ''.join((text or '').split()).lower()


def index_kind(idx: dict) -> str:
    if idx['is_primary_key']:
        return 'PRIMARY KEY'
    if idx['is_unique_constraint']:
        return 'UNIQUE'
    return 'UNIQUE INDEX' if idx['is_unique'] else 'INDEX'


def describe_index(idx: dict) -> str:
    cols = ", ".join(c + (" DESC" if d else "") for c, d in idx['keys'])
    text = f"{index_kind(idx)} [{idx['name']}] ({cols})"
    if idx['includes']:
        text += f" INCLUDE ({', '.join(idx['includes'])})"
    if idx['filter']:
        text += f" WHERE {idx['filter']}"
    return text


def index_equivalent(src: dict, tgt: dict) -> bool:
    """
    target 的 tgt 是否已能取代 source 的 src——以欄位判斷，不看名稱（HRM 手動建的索引
    名稱跟來源不同，但效果一樣就不再重複建）：
      - 鍵欄位與排序方向逐一相同，篩選條件相同
      - src 是 PK → tgt 也得是 PK；src 是 UNIQUE → tgt 也得是 UNIQUE（非唯一索引擋不了重複）
      - src 的 INCLUDE 欄位都已在 tgt 裡（鍵或 INCLUDE 皆可）
    叢集與否不比：同一組欄位不需要再建第二支。
    """
    if [(c, d) for c, d in src['keys']] != [(c, d) for c, d in tgt['keys']]:
        return False
    if _norm_sql(src['filter']) != _norm_sql(tgt['filter']):
        return False
    if src['is_primary_key'] and not tgt['is_primary_key']:
        return False
    if src['is_unique'] and not tgt['is_unique']:
        return False
    tgt_cols = {c for c, _ in tgt['keys']} | set(tgt['includes'])
    return set(src['includes']) <= tgt_cols


def build_index_ddl(table_name: str, idx: dict, named: bool = True,
                    clustered: Optional[bool] = None) -> str:
    """
    組出建 PK／UNIQUE 約束或索引的 DDL。
    named=False：約束交給 SQL Server 自動命名（約束名稱在整個 schema 內不可重複，被占用時用）。
    clustered：None 照來源；False 強制非叢集（target 已有別的叢集索引時用）。
    """
    is_clustered = (idx['type'] == 1) if clustered is None else clustered
    cl_word  = "CLUSTERED" if is_clustered else "NONCLUSTERED"
    key_list = ", ".join(f"{_q(c)} {'DESC' if d else 'ASC'}" for c, d in idx['keys'])
    with_opt = " WITH (IGNORE_DUP_KEY = ON)" if idx['ignore_dup_key'] else ""
    table_q  = _q(table_name)

    if idx['is_primary_key'] or idx['is_unique_constraint']:
        kind = "PRIMARY KEY" if idx['is_primary_key'] else "UNIQUE"
        name = f"CONSTRAINT {_q(idx['name'])} " if named else ""
        return f"ALTER TABLE {table_q} ADD {name}{kind} {cl_word} ({key_list}){with_opt}"

    unique = "UNIQUE " if idx['is_unique'] else ""
    ddl = f"CREATE {unique}{cl_word} INDEX {_q(idx['name'])} ON {table_q} ({key_list})"
    if idx['includes']:
        ddl += " INCLUDE (" + ", ".join(_q(c) for c in idx['includes']) + ")"
    if idx['filter']:
        ddl += f" WHERE {idx['filter']}"
    return ddl + with_opt


def build_check_ddl(table_name: str, chk: dict, named: bool = True) -> str:
    """來源是 WITH NOCHECK 建的（is_not_trusted）就照樣 NOCHECK，否則 WITH CHECK 驗現有資料。"""
    mode = "NOCHECK" if chk['is_not_trusted'] else "CHECK"
    name = f"CONSTRAINT {_q(chk['name'])} " if named else ""
    return f"ALTER TABLE {_q(table_name)} WITH {mode} ADD {name}CHECK {chk['definition']}"


def missing_indexes(src_indexes: List[dict], tgt_indexes: List[dict]) -> List[dict]:
    """source 有、target 沒有等價項目的 rowstore 索引（含 PK／UNIQUE）。"""
    return [s for s in src_indexes if s['type'] in _ROWSTORE_TYPES
            and not any(index_equivalent(s, t) for t in tgt_indexes)]


def missing_checks(src_checks: List[dict], tgt_checks: List[dict]) -> List[dict]:
    """以定義判斷，不看名稱。"""
    have = {_norm_sql(t['definition']) for t in tgt_checks}
    return [c for c in src_checks if _norm_sql(c['definition']) not in have]


def diff_target_indexes(src_engine, tgt_engine, table_name: str) -> List[str]:
    """沿用 target 既有表時，回報缺少的 PK／UNIQUE／索引／CHECK。target 多出來的不報。"""
    if not fetch_column_defs(tgt_engine, table_name):
        return []
    issues = [f"target 缺少 {describe_index(i)}"
              for i in missing_indexes(fetch_index_defs(src_engine, table_name),
                                       fetch_index_defs(tgt_engine, table_name))]
    issues += [f"target 缺少 CHECK [{c['name']}] {c['definition']}"
               for c in missing_checks(fetch_check_defs(src_engine, table_name),
                                       fetch_check_defs(tgt_engine, table_name))]
    return issues


def _name_taken(conn, name: str) -> bool:
    """PK／UNIQUE／CHECK 的約束名稱在 schema 內不可重複（索引名稱只限同一張表）。"""
    lit = _q(name).replace("'", "''")
    return conn.exec_driver_sql(f"SELECT OBJECT_ID(N'{lit}')").scalar() is not None


def _run_ddl(tgt_engine, table_name: str, label: str, ddl: str,
             failures: Optional[List[str]]) -> bool:
    try:
        with tgt_engine.begin() as conn:
            conn.exec_driver_sql(ddl)
        logger.info(f"  ✅ [{table_name}] 已建立 {label}")
        return True
    except Exception as e:
        logger.error(f"  ❌ [{table_name}] 建立 {label} 失敗，繼續處理其他項目：{e}")
        logger.debug(f"     DDL：{ddl}")
        if failures is not None:
            failures.append(f"{table_name}：{label} — {e}")
        return False


def create_target_indexes(src_engine, tgt_engine, table_name: str,
                          failures: Optional[List[str]] = None) -> None:
    """
    搬完資料後依 source 建 PK、UNIQUE 與一般索引（含 INCLUDE、篩選條件、叢集與否、排序方向），
    先建後寫入會讓每筆 INSERT 都要維護索引，所以放在資料搬完之後。
    target 已有等價索引就略過；單項失敗（例如去敏化後 UNIQUE 欄位撞值）記錄後繼續，不中止 clone。
    CHECK 另由 create_target_checks 在 Function 建好之後再建（CHECK 可能呼叫 UDF）。
    """
    try:
        src_indexes = fetch_index_defs(src_engine, table_name)
        tgt_indexes = fetch_index_defs(tgt_engine, table_name)
    except Exception as e:
        logger.warning(f"  ⚠️ 無法讀取 [{table_name}] 的索引定義：{e}")
        if failures is not None:
            failures.append(f"{table_name}：無法讀取索引定義 — {e}")
        return

    for idx in src_indexes:
        if idx['type'] not in _ROWSTORE_TYPES:
            logger.warning(f"  ⚠️ [{table_name}] 略過不支援的索引 [{idx['name']}]（{idx['type_desc']}）")
            if failures is not None:
                failures.append(f"{table_name}：不支援的索引類型 {idx['type_desc']} [{idx['name']}]，未複製")

    has_clustered = any(t['type'] == 1 for t in tgt_indexes)
    for idx in missing_indexes(src_indexes, tgt_indexes):
        clustered = None
        if idx['type'] == 1 and has_clustered:
            clustered = False
            logger.warning(f"  ⚠️ [{table_name}] 已有叢集索引，[{idx['name']}] 改建為非叢集")
        named = True
        if idx['is_primary_key'] or idx['is_unique_constraint']:
            with tgt_engine.connect() as conn:
                named = not _name_taken(conn, idx['name'])
            if not named:
                logger.warning(f"  ⚠️ 約束名稱 [{idx['name']}] 已被占用，改由 SQL Server 自動命名")
        ddl = build_index_ddl(table_name, idx, named=named, clustered=clustered)
        if _run_ddl(tgt_engine, table_name, describe_index(idx), ddl, failures):
            has_clustered = has_clustered or (idx['type'] == 1 and clustered is None)


def create_target_checks(src_engine, tgt_engine, table_name: str,
                         failures: Optional[List[str]] = None) -> None:
    """依 source 建 CHECK 約束；資料不符等原因建不起來就記錄並繼續。"""
    try:
        todo = missing_checks(fetch_check_defs(src_engine, table_name),
                              fetch_check_defs(tgt_engine, table_name))
    except Exception as e:
        logger.warning(f"  ⚠️ 無法讀取 [{table_name}] 的 CHECK 定義：{e}")
        if failures is not None:
            failures.append(f"{table_name}：無法讀取 CHECK 定義 — {e}")
        return
    for chk in todo:
        with tgt_engine.connect() as conn:
            named = not _name_taken(conn, chk['name'])
        if not named:
            logger.warning(f"  ⚠️ 約束名稱 [{chk['name']}] 已被占用，改由 SQL Server 自動命名")
        _run_ddl(tgt_engine, table_name, f"CHECK [{chk['name']}] {chk['definition']}",
                 build_check_ddl(table_name, chk, named=named), failures)


_COLLATION_QUERY = """
    SELECT CAST(DATABASEPROPERTYEX(DB_NAME(), 'Collation') AS nvarchar(128)),
           CAST(SERVERPROPERTY('Collation') AS nvarchar(128))
"""


def fetch_collations(engine) -> tuple:
    """回傳 (資料庫預設 collation, 伺服器預設 collation)。"""
    with engine.connect() as conn:
        db_coll, server_coll = conn.exec_driver_sql(_COLLATION_QUERY).fetchone()
    return db_coll, server_coll


def check_collations(src_engine, tgt_engine) -> List[str]:
    """
    比對 source／target 的資料庫預設 collation，回傳「必須中止」的問題清單。

    target 資料庫若由本工具建立（ensure_target_database）會沿用 source collation；事先建好的則不一定。逐欄 COLLATE 只能保住資料表欄位；
    資料庫預設 collation 還決定 SP／View 裡沒加 N 前綴的中文常值怎麼解讀，不一致就會變 ???，
    所以列為中止條件。target 伺服器預設 collation（= tempdb，#temp 表的 varchar 用它）
    跟 source 伺服器不一致只記警告：要換得重建容器（MSSQL_COLLATION），不是這裡修得了的。
    （伺服器與資料庫可以不同，例如 UAT 是伺服器 CI_AS、資料庫 BIN，所以伺服器只跟伺服器比。）
    """
    src_db, src_server = fetch_collations(src_engine)
    tgt_db, tgt_server = fetch_collations(tgt_engine)
    logger.info(f"Collation：source DB = {src_db}，server = {src_server}；"
                f"target DB = {tgt_db}，server = {tgt_server}")

    if tgt_server and src_server and tgt_server.lower() != src_server.lower():
        logger.warning(
            f"  ⚠️ target 伺服器預設 collation 為 {tgt_server}，與 source 伺服器（{src_server}）不同——"
            f"SP 裡 #temp 表的 varchar 欄位會用 {tgt_server}，可能出現 ??? 或 Msg 468 collation 衝突。"
            f"\n     要根治請以 MSSQL_COLLATION={src_server} 重建容器。"
        )

    if src_db and tgt_db and src_db.lower() != tgt_db.lower():
        return [
            f"target 資料庫預設 collation 為 {tgt_db}，source 為 {src_db}。",
            f"請先以相同 collation 建立 target 資料庫：CREATE DATABASE [<name>] COLLATE {src_db}",
            f"（既有庫可用 ALTER DATABASE [<name>] COLLATE {src_db}，但不會改動已存在的欄位）",
        ]
    return []


# ---------------------------------------------------------------------------
# DDL fetch & preprocessing
# ---------------------------------------------------------------------------

def fetch_ddl(engine, object_name: str, object_type: str) -> str:
    """
    Views / SPs / Functions：使用 OBJECT_DEFINITION(OBJECT_ID(name))
    Triggers：同上，但加入 parent table 資訊說明
    回傳原始 CREATE 語法字串
    """
    query = f"SELECT OBJECT_DEFINITION(OBJECT_ID('{object_name}'))"
    with engine.connect() as conn:
        result = conn.exec_driver_sql(query).scalar()
        if not result:
            return ""
        if object_type == "TRIGGER":
            parent_q = f"SELECT OBJECT_NAME(parent_id) FROM sys.triggers WHERE object_id = OBJECT_ID('{object_name}')"
            parent = conn.exec_driver_sql(parent_q).scalar()
            return f"-- TRIGGER FOR TABLE: {parent}\n{result}"
        return result


def fetch_dependencies(engine, object_name: str) -> List[Dict[str, str]]:
    """
    查詢 sys.sql_expression_dependencies
    回傳 [{"name": "EMP_DATA", "type": "TABLE"}, ...]
    """
    query = f"""
        SELECT referenced_entity_name, referenced_class_desc
        FROM sys.sql_expression_dependencies
        WHERE referencing_id = OBJECT_ID('{object_name}')
    """
    with engine.connect() as conn:
        deps = []
        for row in conn.exec_driver_sql(query):
            deps.append({"name": row[0], "type": row[1] or "UNKNOWN"})
        return deps


def retarget_ddl(ddl: str, src_db: str, tgt_db: str) -> str:
    """
    將來源 DDL 調整為可在 Target DB 執行的形式。**僅供 clone 流程使用**——
    備份流程絕不可呼叫，否則存下來的會是目標端版本，git 比對基準就失真了。

    1. 用 regex 替換三段式名稱中的來源 DB 名稱為目標 DB 名稱
    2. 確保 CREATE/ALTER VIEW 後的物件名稱有 [] 包裹
    3. 修正常見的 SQL Server 語法相容性問題 (如 float % int)
    """
    if not ddl:
        return ""

    pattern = re.compile(re.escape(f"[{src_db}]"), re.IGNORECASE)
    ddl = pattern.sub(f"[{tgt_db}]", ddl)

    ddl = re.sub(
        r'(?i)((?:CREATE|ALTER)\s+(?:OR\s+ALTER\s+)?VIEW\s+(?:\[?\w+\]?\.)?)(?!\[)([\w\-]+)',
        r'\1[\2]',
        ddl,
        count=1,
    )

    ddl = re.sub(
        r"((?:isNull\(\s*)?sum\([^)]+\)(?:\s*,\s*0\s*\))?)(\s*%\s*\d+)",
        r"CAST(\1 AS INT)\2",
        ddl,
        flags=re.IGNORECASE
    )

    return ddl


# 保留原名供 clone 流程呼叫，行為與拆分前完全一致。
# 待日後要把 clone 也切換成 CREATE OR ALTER 時，
# 在此串上 ddl_backup.normalize_ddl() 並移除各 clone_* 的 DROP 敘述即可。
preprocess_ddl = retarget_ddl


def topological_sort(objects: List[str], engine) -> List[str]:
    """
    利用 sys.sql_expression_dependencies 建立相依圖
    回傳符合建立順序的物件名稱清單
    Cycle 偵測：若發現循環相依，記錄 warning 並跳過排序
    """
    adj      = {obj: [] for obj in objects}
    indegree = {obj: 0  for obj in objects}

    for obj in objects:
        for d in fetch_dependencies(engine, obj):
            dep_name = d["name"]
            if dep_name in objects:
                adj[dep_name].append(obj)
                indegree[obj] += 1

    queue          = [obj for obj in objects if indegree[obj] == 0]
    sorted_objects = []

    while queue:
        curr = queue.pop(0)
        sorted_objects.append(curr)
        for neighbor in adj[curr]:
            indegree[neighbor] -= 1
            if indegree[neighbor] == 0:
                queue.append(neighbor)

    if len(sorted_objects) != len(objects):
        logger.warning("Topological sort detected a cycle. Skipping strict sorting for some objects.")
        for obj in objects:
            if obj not in sorted_objects:
                sorted_objects.append(obj)

    return sorted_objects


# ---------------------------------------------------------------------------
# Clone executors
# ---------------------------------------------------------------------------

def clone_views(selected_views: List[str], src_engine, tgt_engine, src_db: str, tgt_db: str,
                retry_items: list = None) -> None:
    if not selected_views:
        return
    sorted_views = topological_sort(selected_views, src_engine)
    logger.info(f"開始複製 Views ({len(sorted_views)} 個)")
    for view in sorted_views:
        ddl = ""
        try:
            ddl = fetch_ddl(src_engine, view, "VIEW")
            ddl = preprocess_ddl(ddl, src_db, tgt_db)
            safe_view_str = view.replace("'", "''")
            safe_view_id  = view.replace("]", "]]")
            drop_stmt = f"IF OBJECT_ID('{safe_view_str}', 'V') IS NOT NULL DROP VIEW [{safe_view_id}];"
            with tgt_engine.connect() as conn:
                conn.exec_driver_sql(drop_stmt)
                if ddl.strip():
                    conn.exec_driver_sql(ddl)
                conn.commit()
            logger.info(f"✅ View {view} 複製成功")
        except Exception as e:
            logger.error(f"❌ View {view} 複製失敗: {e}")
            if retry_items is not None and ddl.strip():
                safe_str = view.replace("'", "''")
                safe_id  = view.replace("]", "]]")
                retry_items.append({
                    "obj_type": "VIEW",
                    "name": view,
                    "ddl": ddl,
                    "drop_stmt": f"IF OBJECT_ID('{safe_str}', 'V') IS NOT NULL DROP VIEW [{safe_id}];",
                    "error": str(e),
                })


def clone_sps_and_functions(selected: List[str], src_engine, tgt_engine, src_db: str, tgt_db: str,
                            is_func: bool, retry_items: list = None) -> None:
    if not selected:
        return
    sorted_objs  = topological_sort(selected, src_engine)
    obj_type_str = "Function" if is_func else "Stored Procedure"
    logger.info(f"開始複製 {obj_type_str}s ({len(sorted_objs)} 個)")

    for obj in sorted_objs:
        ddl = ""
        try:
            ddl = fetch_ddl(src_engine, obj, "FUNCTION" if is_func else "SP")
            ddl = preprocess_ddl(ddl, src_db, tgt_db)
            drop_type = "FUNCTION" if is_func else "PROCEDURE"
            safe_str  = obj.replace("'", "''")
            safe_id   = obj.replace("]", "]]")
            drop_stmt = (
                f"IF OBJECT_ID('{safe_str}') IS NOT NULL"
                f" AND OBJECTPROPERTY(OBJECT_ID('{safe_str}'), 'IsMSShipped') = 0"
                f" DROP {drop_type} [{safe_id}];"
            )
            with tgt_engine.connect() as conn:
                conn.exec_driver_sql(drop_stmt)
                if ddl.strip():
                    conn.exec_driver_sql(ddl)
                conn.commit()
            logger.info(f"✅ {obj_type_str} {obj} 複製成功")
        except Exception as e:
            logger.error(f"❌ {obj_type_str} {obj} 複製失敗: {e}")
            if retry_items is not None and ddl.strip():
                safe_str  = obj.replace("'", "''")
                safe_id   = obj.replace("]", "]]")
                drop_type = "FUNCTION" if is_func else "PROCEDURE"
                retry_items.append({
                    "obj_type": "FUNCTION" if is_func else "SP",
                    "name": obj,
                    "ddl": ddl,
                    "drop_stmt": f"IF OBJECT_ID('{safe_str}') IS NOT NULL DROP {drop_type} [{safe_id}];",
                    "error": str(e),
                })


def clone_triggers(selected_triggers: List[str], src_engine, tgt_engine, src_db: str, tgt_db: str,
                   retry_items: list = None) -> None:
    if not selected_triggers:
        return
    logger.warning(f"⚠️ 注意：開始複製 Triggers ({len(selected_triggers)} 個)，請確認其對目標 DB 寫入無干擾。")
    for obj in selected_triggers:
        ddl = ""
        try:
            ddl = fetch_ddl(src_engine, obj, "TRIGGER")
            ddl = preprocess_ddl(ddl, src_db, tgt_db)
            safe_str  = obj.replace("'", "''")
            safe_id   = obj.replace("]", "]]")
            drop_stmt = f"IF OBJECT_ID('{safe_str}', 'TR') IS NOT NULL DROP TRIGGER [{safe_id}];"
            with tgt_engine.connect() as conn:
                conn.exec_driver_sql(drop_stmt)
                if ddl.strip():
                    conn.exec_driver_sql(ddl)
                conn.commit()
            logger.info(f"✅ Trigger {obj} 複製成功")
        except Exception as e:
            logger.error(f"❌ Trigger {obj} 複製失敗: {e}")
            if retry_items is not None and ddl.strip():
                safe_str = obj.replace("'", "''")
                safe_id  = obj.replace("]", "]]")
                retry_items.append({
                    "obj_type": "TRIGGER",
                    "name": obj,
                    "ddl": ddl,
                    "drop_stmt": f"IF OBJECT_ID('{safe_str}', 'TR') IS NOT NULL DROP TRIGGER [{safe_id}];",
                    "error": str(e),
                })


def write_retry_script(retry_items: list, src_db: str, tgt_db: str) -> None:
    """
    將 Clone 過程中失敗的 DDL 物件輸出為可重執行的 SQL 腳本。
    使用者補設 Linked Server 等環境後，直接執行此腳本即可。
    """
    if not retry_items:
        return

    linked_servers: set[str] = set()
    for item in retry_items:
        m = re.search(r"Could not find server '([^']+)'", item["error"])
        if m:
            linked_servers.add(m.group(1))

    header_lines = [
        "-- ================================================================",
        f"-- Clone Retry Script  |  產生時間: {_DATE_STR}",
        f"-- Source DB: [{src_db}]",
        f"-- Target DB: [{tgt_db}]",
        "--",
        f"-- 共 {len(retry_items)} 個物件因環境因素無法自動複製。",
    ]
    if linked_servers:
        header_lines.append("-- 執行前請先在 Target SQL Server 設定以下 Linked Server：")
        for ls in sorted(linked_servers):
            header_lines.append(f"--   EXEC sp_addlinkedserver '{ls}', '<provider>', '<datasrc>', ...")
    header_lines += [
        "-- ================================================================",
        "",
        f"USE [{tgt_db.replace(']', ']]')}];",
        "GO",
        "",
    ]

    type_order  = ["VIEW", "FUNCTION", "SP", "TRIGGER"]
    type_labels = {"VIEW": "VIEWS", "FUNCTION": "FUNCTIONS",
                   "SP": "STORED PROCEDURES", "TRIGGER": "TRIGGERS"}
    by_type = {t: [i for i in retry_items if i["obj_type"] == t] for t in type_order}

    body_lines: list[str] = []
    for obj_type in type_order:
        items = by_type[obj_type]
        if not items:
            continue
        label = type_labels[obj_type]
        body_lines.append(f"-- ── {label} ({len(items)}) {'─' * max(0, 54 - len(label))}")
        body_lines.append("")
        for item in items:
            short_err = str(item["error"]).split("\n")[0][:160]
            body_lines.append(f"-- [{item['name']}]")
            body_lines.append(f"-- 失敗原因: {short_err}")
            body_lines.append(item["drop_stmt"])
            body_lines.append("GO")
            if item["ddl"].strip():
                body_lines.append(item["ddl"].strip())
                body_lines.append("GO")
            body_lines.append("")

    with open(RETRY_SCRIPT_FILENAME, "w", encoding="utf-8") as f:
        f.write("\n".join(header_lines + body_lines))

    logger.info(f"📄 {len(retry_items)} 個失敗物件的 DDL 已輸出至 {RETRY_SCRIPT_FILENAME}")


# ---------------------------------------------------------------------------
# DB connection
# ---------------------------------------------------------------------------

def quote_ident(name: str) -> str:
    """T-SQL 的 QUOTENAME：以 [] 包住，內含的 ] 重複一次。"""
    return "[" + name.replace("]", "]]") + "]"


def build_create_database_sql(db_name: str, collation: str) -> str:
    if not _COLLATION_NAME.match(collation or ""):
        raise ValueError(f"不合法的 collation 名稱：{collation!r}")
    return f"CREATE DATABASE {quote_ident(db_name)} COLLATE {collation}"


def build_dba_instructions(db_name: str, collation: str, uid: str) -> List[str]:
    """權限不足時給 DBA 的處理方式：代為建庫並授權，或授予建庫權限。"""
    db, login = quote_ident(db_name), quote_ident(uid)
    return [
        "   請 DBA 擇一處理：",
        "   (1) 代為建立資料庫並授權給此帳號：",
        f"       {build_create_database_sql(db_name, collation)};",
        f"       USE {db}; CREATE USER {login} FOR LOGIN {login}; ALTER ROLE db_owner ADD MEMBER {login};",
        "   (2) 授予此帳號建立資料庫的權限，再重新執行本工具：",
        f"       ALTER SERVER ROLE dbcreator ADD MEMBER {login};",
    ]


def _sql_error_number(exc) -> Optional[int]:
    """取出 SQL Server 錯誤號碼；SQLAlchemy 包過的例外看 .orig（pymssql 的 args[0]）。"""
    orig = getattr(exc, "orig", exc)
    args = getattr(orig, "args", ())
    if args and isinstance(args[0], int):
        return args[0]
    return None


def is_permission_error(exc) -> bool:
    """262 = CREATE DATABASE permission denied in database 'master'。"""
    return _sql_error_number(exc) == 262 or "permission denied" in str(exc).lower()


def probe_database_access(cfg: dict, build_conn_str) -> Optional[tuple]:
    """
    用同一組帳密連 master，回傳 (資料庫是否存在, 此 login 能否進入)；連 master 也失敗時回 None。

    資料庫存在但 login 沒有使用者對應時，SQL Server 回給 pymssql 的是 18456 Login failed，
    跟密碼打錯同一個號碼，只能這樣另外問 master 才分得出來。
    """
    eng = create_engine(build_conn_str(dict(cfg, database='master')))
    try:
        with eng.connect() as conn:
            db_id, access = conn.exec_driver_sql(
                "SELECT DB_ID(%(db)s), HAS_DBACCESS(%(db)s)", {"db": cfg['database']}
            ).fetchone()
        return db_id is not None, bool(access)
    except Exception:
        return None
    finally:
        eng.dispose()


def _default_confirm(prompt: str) -> bool:
    import sys
    if not sys.stdin or not sys.stdin.isatty():
        logger.error("   目前不是互動式終端機，無法詢問。要自動建立請加 --create-target-db。")
        return False
    return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")


def ensure_target_database(src_engine, tgt_config: dict, build_conn_str,
                           auto_create: bool = False, confirm=_default_confirm) -> bool:
    """
    確認 target 資料庫存在；不存在就詢問是否以 source 的資料庫 collation 建立。

    回傳 True：資料庫已存在或已建立，可以接著連線。
    回傳 False：使用者拒絕、帳號沒有建庫權限，或建立失敗——呼叫端應中止。

    先連 target 伺服器的 master 查 DB_ID，而不是等連線失敗再解析錯誤：連不進去的錯誤
    （18456）分不出「資料庫不存在」和「存在但這個 login 在裡面沒有使用者」，兩者處理方式不同。
    """
    db_name, uid = tgt_config['database'], tgt_config['uid']
    if not db_name or db_name.lower() == 'master':
        return True

    master = create_engine(build_conn_str(dict(tgt_config, database='master')),
                           isolation_level="AUTOCOMMIT")
    try:
        try:
            with master.connect() as conn:
                db_id, can_create = conn.exec_driver_sql(
                    "SELECT DB_ID(%(db)s), HAS_PERMS_BY_NAME(NULL, NULL, 'CREATE ANY DATABASE')",
                    {"db": db_name},
                ).fetchone()
        except Exception as e:
            # 連 master 都失敗（帳密錯、伺服器不通）：交給後面的正式連線回報實際錯誤
            logger.debug(f"無法連線 target master 檢查資料庫是否存在：{e}")
            return True

        if db_id is not None:
            return True

        src_collation, _ = fetch_collations(src_engine)
        if not src_collation:
            logger.error(f"❌ 目標資料庫 {db_name} 不存在，且讀不到來源資料庫的 collation，無法代為建立。")
            return False
        sql = build_create_database_sql(db_name, src_collation)

        logger.warning(f"⚠️ 目標資料庫 {db_name} 不存在（{tgt_config['server']}）。")
        if not can_create:
            logger.error(f"❌ 帳號 {uid} 沒有建立資料庫的權限（CREATE ANY DATABASE）。")
            for line in build_dba_instructions(db_name, src_collation, uid):
                logger.error(line)
            return False

        logger.info(f"   將執行：{sql}")
        if not (auto_create or confirm(f"目標資料庫 {db_name} 不存在：確認執行?\n  {sql}\n")):
            logger.info("   已取消，未建立資料庫。")
            return False

        try:
            with master.connect() as conn:
                conn.exec_driver_sql(sql)
        except Exception as e:
            if is_permission_error(e):
                logger.error(f"❌ 建立資料庫被拒（權限不足）：{e}")
                for line in build_dba_instructions(db_name, src_collation, uid):
                    logger.error(line)
            else:
                logger.error(f"❌ 建立資料庫失敗：{e}")
            return False

        logger.info(f"✅ 已建立目標資料庫 {db_name}（COLLATE {src_collation}）")
        return True
    finally:
        master.dispose()


def get_db_connection(args=None, project=None):
    """
    Setup source and target database connections.
    Priority: CLI arg > Env var > Project stored config > empty string.
    """
    print("\n--- 設定資料庫連線 ---")

    proj_cfg = {}
    if project is not None:
        proj_cfg = config_mgr.get_connection_config(project.id)

    cli_has_src = args and any(getattr(args, k, None) for k in
                               ["src_server", "src_database", "src_uid", "src_pwd"])
    if project is not None and proj_cfg.get("demo_mode") and not cli_has_src:
        logger.info("🎭 Demo 模式（專案設定）")
        return None, None, "", ""

    def get_conf(arg_name, env_name, proj_key, default_val=""):
        if args and getattr(args, arg_name, None):
            return getattr(args, arg_name)
        env_val = os.environ.get(env_name)
        if env_val:
            return env_val
        return proj_cfg.get(proj_key, default_val)

    src_config = {
        'server':   get_conf('src_server',   'SRC_DB_SERVER', 'src_server'),
        'database': get_conf('src_database', 'SRC_DB_NAME',   'src_database'),
        'uid':      get_conf('src_uid',      'SRC_DB_UID',    'src_uid'),
        'pwd':      get_conf('src_pwd',      'SRC_DB_PWD',    'src_pwd'),
    }
    tgt_config = {
        'server':   get_conf('tgt_server',   'TGT_DB_SERVER', 'tgt_server'),
        'database': get_conf('tgt_database', 'TGT_DB_NAME',   'tgt_database'),
        'uid':      get_conf('tgt_uid',      'TGT_DB_UID',    'tgt_uid'),
        'pwd':      get_conf('tgt_pwd',      'TGT_DB_PWD',    'tgt_pwd'),
    }

    def build_conn_str(cfg):
        encoded_pwd = urllib.parse.quote_plus(cfg['pwd'])
        return f"mssql+pymssql://{cfg['uid']}:{encoded_pwd}@{cfg['server']}/{cfg['database']}"

    logger.info(f"來源 (Source): {src_config['server']} ({src_config['uid']})")
    logger.info(f"目標 (Target): {tgt_config['server']} ({tgt_config['uid']})")

    try:
        src_engine = create_engine(build_conn_str(src_config))
        with src_engine.connect() as conn:
            logger.info("✅ 來源資料庫連線成功！")
    except Exception as e:
        logger.error(f"❌ 來源資料庫連線失敗: {e}")
        return None, None, "", ""

    auto_create = bool(args and getattr(args, 'create_target_db', False))
    if not ensure_target_database(src_engine, tgt_config, build_conn_str, auto_create=auto_create):
        return None, None, "", ""

    try:
        tgt_engine = create_engine(build_conn_str(tgt_config))
        with tgt_engine.connect() as conn:
            logger.info("✅ 目標資料庫連線成功！")
    except Exception as e:
        logger.error(f"❌ 目標資料庫連線失敗: {e}")
        if probe_database_access(tgt_config, build_conn_str) == (True, False):
            # 帳密正確、資料庫存在，但這個 login 在庫裡沒有使用者
            login = quote_ident(tgt_config['uid'])
            logger.error(f"   帳號 {tgt_config['uid']} 在 {tgt_config['database']} 裡沒有使用者對應，請 DBA 執行：")
            logger.error(f"       USE {quote_ident(tgt_config['database'])}; "
                         f"CREATE USER {login} FOR LOGIN {login}; ALTER ROLE db_owner ADD MEMBER {login};")
        return None, None, "", ""

    return src_engine, tgt_engine, src_config['database'], tgt_config['database']
