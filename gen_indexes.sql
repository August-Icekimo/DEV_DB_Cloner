/* ============================================================================
 * gen_indexes.sql  —  PK／UNIQUE／索引／CHECK 補齊腳本「產生器」
 *
 * 背景：DEV_DB_Cloner 2026-12 之前只建欄位，clone 出來的測試庫幾乎沒有任何索引
 *       （hrm_1111：218 張表有 214 張沒有索引）。效能量不準——SRC0700 的
 *       sp_SRB0400_ADJ 對 LEAVE_DATA／LEAVE_SUM_DATA 逐人整表掃描；也沒有 PK／UNIQUE／
 *       CHECK 擋住重複或不合法的寫入。重新 clone 的庫會自動帶上，不需要本腳本。
 *       外鍵（FK）不帶：篩選只複製部分資料時，子表會參照到不存在的父資料。
 *
 * 用法：
 *   1. 在【來源庫】執行本腳本（UAT 172.22.1.130 / hrm），只讀、不改任何東西。
 *   2. 結果每列一句 T-SQL，整欄複製（或用 sqlcmd 輸出成檔）。
 *   3. 在【目標測試庫】執行輸出內容（單一批次，不需 GO）。
 *
 *   建議用 sqlcmd 輸出成 UTF-8 檔（-I：QUOTED_IDENTIFIER ON，sqlcmd 預設是 OFF）：
 *     sqlcmd -S 172.22.1.130 -d hrm -U <user> -P <pwd> -I -i gen_indexes.sql \
 *            -o apply_indexes.sql -h -1 -y 8000 -f 65001
 *     sqlcmd -S <目標> -d <測試庫> -U <user> -P <pwd> -I -i apply_indexes.sql -f 65001
 *   sqlcmd 的 -h -1 不能搭配 -y 0，單句最長 8000 字元。有任何一句超過時，產出的第一行
 *   會是 THROW，整批不執行（不會執行到被截斷的半句）；這時改用 SSMS 執行本腳本、
 *   把結果複製出來。
 *   產出的腳本開頭會設好篩選索引需要的 SET 選項（QUOTED_IDENTIFIER 等），另接一個 GO。
 *
 * 帶的項目：啟用中的叢集／非叢集 rowstore 索引（含 PK、UNIQUE 約束），保留鍵欄位順序、
 *   排序方向、INCLUDE、篩選條件、叢集與否、唯一性、IGNORE_DUP_KEY；啟用中的 CHECK 約束。
 *   不帶：停用或 hypothetical 的索引、XML／空間／columnstore 索引、統計資訊、FK。
 *   每張表的順序：叢集索引 → 其他索引 → CHECK（先建叢集，非叢集才不用跟著重建）。
 *
 * 產出的腳本特性（可重複執行）：
 *   - 目標端表不存在 → 略過（計入 skipped）
 *   - 目標端已有等價索引 → 略過。以欄位判斷，不以名稱判斷：鍵欄位與排序方向逐一相同、
 *     篩選條件相同、INCLUDE 已涵蓋；來源是 PK 時目標也得是 PK，來源是唯一時目標也得是唯一
 *     （例如 hrm_1111 上 HRM 手動建的 IX_LEAVE_DATA_EMP_DATE 會取代來源同欄位的非唯一索引，
 *      但取代不了 PK）
 *   - 目標端已有定義相同的 CHECK（不論名稱）→ 略過
 *   - 名稱衝突：約束名稱（PK／UNIQUE／CHECK）在目標端已被占用 → 建成未命名約束；
 *     索引名稱在同一張表已被別支占用 → 改名為 <原名>_SRC
 *   - 來源是叢集、但目標端該表已有別的叢集索引 → 改建為非叢集
 *   - CHECK 一律 WITH CHECK 驗證現有資料（來源是 NOCHECK 建的則照樣 NOCHECK）；
 *     資料不符就失敗、記錄後繼續
 *   - 每句獨立 TRY/CATCH，單句失敗不中斷，最後印出 added / skipped / failed 統計
 * ========================================================================== */
SET NOCOUNT ON;
SET QUOTED_IDENTIFIER ON;   -- XML 方法（FOR XML ... .value）需要
GO

WITH ix AS (
    SELECT
        s.name AS sch, t.name AS tbl, i.name AS iname, t.object_id, i.index_id,
        i.type, i.is_unique, i.is_primary_key, i.is_unique_constraint, i.ignore_dup_key,
        tblL     = REPLACE(QUOTENAME(s.name) + N'.' + QUOTENAME(t.name), N'''', N''''''),
        nameL    = REPLACE(i.name, N'''', N''''''),
        nameQL   = REPLACE(QUOTENAME(i.name), N'''', N''''''),
        consQL   = REPLACE(QUOTENAME(s.name) + N'.' + QUOTENAME(i.name), N'''', N''''''),
        altQL    = REPLACE(QUOTENAME(LEFT(i.name, 124) + N'_SRC'), N'''', N''''''),
        filterL  = REPLACE(ISNULL(i.filter_definition, N''), N'''', N''''''),
        -- 等價判斷用的鍵欄位簽章：欄名[ DESC]，逗號開頭串接（目標端以同樣方式組出來比對）
        keySigL  = REPLACE(ISNULL((
                       SELECT N',' + c.name + CASE WHEN ic.is_descending_key = 1 THEN N' DESC' ELSE N'' END
                       FROM sys.index_columns ic
                       JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id
                       WHERE ic.object_id = i.object_id AND ic.index_id = i.index_id AND ic.key_ordinal > 0
                       ORDER BY ic.key_ordinal
                       FOR XML PATH(''), TYPE).value('.', 'nvarchar(max)'), N''), N'''', N''''''),
        keyListL = REPLACE(STUFF((
                       SELECT N', ' + QUOTENAME(c.name) + CASE WHEN ic.is_descending_key = 1 THEN N' DESC' ELSE N' ASC' END
                       FROM sys.index_columns ic
                       JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id
                       WHERE ic.object_id = i.object_id AND ic.index_id = i.index_id AND ic.key_ordinal > 0
                       ORDER BY ic.key_ordinal
                       FOR XML PATH(''), TYPE).value('.', 'nvarchar(max)'), 1, 2, N''), N'''', N''''''),
        inclListL = REPLACE(STUFF((
                       SELECT N', ' + QUOTENAME(c.name)
                       FROM sys.index_columns ic
                       JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id
                       WHERE ic.object_id = i.object_id AND ic.index_id = i.index_id AND ic.is_included_column = 1
                       ORDER BY ic.index_column_id
                       FOR XML PATH(''), TYPE).value('.', 'nvarchar(max)'), 1, 2, N''), N'''', N''''''),
        -- INCLUDE 欄名的 IN 清單，已是可直接放進產出腳本的 N'..' 常值
        inclIn   = STUFF((
                       SELECT N', N''' + REPLACE(c.name, N'''', N'''''') + N''''
                       FROM sys.index_columns ic
                       JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id
                       WHERE ic.object_id = i.object_id AND ic.index_id = i.index_id AND ic.is_included_column = 1
                       ORDER BY ic.index_column_id
                       FOR XML PATH(''), TYPE).value('.', 'nvarchar(max)'), 1, 2, N''),
        inclCnt  = (SELECT COUNT(*) FROM sys.index_columns ic
                    WHERE ic.object_id = i.object_id AND ic.index_id = i.index_id AND ic.is_included_column = 1)
    FROM sys.indexes i
    JOIN sys.tables  t ON t.object_id = i.object_id
    JOIN sys.schemas s ON s.schema_id = t.schema_id
    WHERE t.is_ms_shipped = 0
      AND i.type IN (1, 2)                 -- 叢集／非叢集 rowstore
      AND i.is_disabled = 0 AND i.is_hypothetical = 0
),
ix_stmt AS (
    SELECT sch, tbl, phase = CASE WHEN type = 1 THEN 1 ELSE 2 END, iname AS oname,
        stmt = CONCAT(
            N'IF OBJECT_ID(N''', tblL, N''', ''U'') IS NULL SET @skipped += 1;',
            -- 等價索引已存在（以欄位判斷）
            N' ELSE IF EXISTS (SELECT 1 FROM sys.indexes x WHERE x.object_id = OBJECT_ID(N''', tblL, N''')',
            N' AND x.type IN (1, 2) AND x.is_disabled = 0 AND x.is_hypothetical = 0',
            CASE WHEN is_primary_key = 1 THEN N' AND x.is_primary_key = 1'
                 WHEN is_unique = 1      THEN N' AND x.is_unique = 1' ELSE N'' END,
            N' AND ISNULL(x.filter_definition, N'''') = N''', filterL, N'''',
            N' AND ISNULL((SELECT N'','' + c.name + CASE WHEN ic.is_descending_key = 1 THEN N'' DESC'' ELSE N'''' END',
            N' FROM sys.index_columns ic JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id',
            N' WHERE ic.object_id = x.object_id AND ic.index_id = x.index_id AND ic.key_ordinal > 0 ORDER BY ic.key_ordinal',
            N' FOR XML PATH(''''), TYPE).value(''.'', ''nvarchar(max)''), N'''') = N''', keySigL, N'''',
            CASE WHEN inclCnt > 0 THEN CONCAT(
                N' AND (SELECT COUNT(*) FROM sys.index_columns ic JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id',
                N' WHERE ic.object_id = x.object_id AND ic.index_id = x.index_id AND c.name IN (', inclIn, N')) = ', inclCnt)
            ELSE N'' END,
            N') SET @skipped += 1;',
            N' ELSE BEGIN BEGIN TRY',
            CASE WHEN is_primary_key = 1 OR is_unique_constraint = 1 THEN CONCAT(
                N' SET @sql = N''ALTER TABLE ', tblL, N' ADD ''',
                N' + CASE WHEN OBJECT_ID(N''', consQL, N''') IS NULL THEN N''CONSTRAINT ', nameQL, N' '' ELSE N'''' END',
                N' + N''', CASE WHEN is_primary_key = 1 THEN N'PRIMARY KEY ' ELSE N'UNIQUE ' END, N'''')
            ELSE CONCAT(
                N' SET @sql = N''CREATE ', CASE WHEN is_unique = 1 THEN N'UNIQUE ' ELSE N'' END, N'''')
            END,
            CASE WHEN type = 1
                 THEN CONCAT(N' + CASE WHEN EXISTS (SELECT 1 FROM sys.indexes WHERE object_id = OBJECT_ID(N''', tblL,
                             N''') AND type = 1) THEN N''NONCLUSTERED'' ELSE N''CLUSTERED'' END')
                 ELSE N' + N''NONCLUSTERED''' END,
            CASE WHEN is_primary_key = 1 OR is_unique_constraint = 1
                 THEN CONCAT(N' + N'' (', keyListL, N')')
                 ELSE CONCAT(
                     N' + N'' INDEX '' + CASE WHEN EXISTS (SELECT 1 FROM sys.indexes WHERE object_id = OBJECT_ID(N''', tblL,
                     N''') AND name = N''', nameL, N''') THEN N''', altQL, N''' ELSE N''', nameQL, N''' END',
                     N' + N'' ON ', tblL, N' (', keyListL, N')',
                     CASE WHEN inclCnt > 0 THEN CONCAT(N' INCLUDE (', inclListL, N')') ELSE N'' END,
                     CASE WHEN filterL <> N'' THEN CONCAT(N' WHERE ', filterL) ELSE N'' END)
            END,
            CASE WHEN ignore_dup_key = 1 THEN N' WITH (IGNORE_DUP_KEY = ON)' ELSE N'' END,
            N''';',
            N' EXEC (@sql); SET @added += 1;',
            N' END TRY BEGIN CATCH SET @failed += 1;',
            N' PRINT CONCAT(N''FAIL ', tblL, N' ', nameL, N': '', ERROR_MESSAGE()); END CATCH END;'
        )
    FROM ix
),
ck_stmt AS (
    SELECT s.name AS sch, t.name AS tbl, phase = 3, cc.name AS oname,
        stmt = CONCAT(
            N'IF OBJECT_ID(N''', REPLACE(QUOTENAME(s.name) + N'.' + QUOTENAME(t.name), N'''', N''''''), N''', ''U'') IS NULL SET @skipped += 1;',
            N' ELSE IF EXISTS (SELECT 1 FROM sys.check_constraints WHERE parent_object_id = OBJECT_ID(N''',
            REPLACE(QUOTENAME(s.name) + N'.' + QUOTENAME(t.name), N'''', N''''''),
            N''') AND definition = N''', REPLACE(cc.definition, N'''', N''''''), N''') SET @skipped += 1;',
            N' ELSE BEGIN BEGIN TRY',
            N' SET @sql = N''ALTER TABLE ', REPLACE(QUOTENAME(s.name) + N'.' + QUOTENAME(t.name), N'''', N''''''),
            N' WITH ', CASE WHEN cc.is_not_trusted = 1 THEN N'NOCHECK' ELSE N'CHECK' END, N' ADD ''',
            N' + CASE WHEN OBJECT_ID(N''', REPLACE(QUOTENAME(s.name) + N'.' + QUOTENAME(cc.name), N'''', N''''''),
            N''') IS NULL THEN N''CONSTRAINT ', REPLACE(QUOTENAME(cc.name), N'''', N''''''), N' '' ELSE N'''' END',
            N' + N''CHECK ', REPLACE(cc.definition, N'''', N''''''), N''';',
            N' EXEC (@sql); SET @added += 1;',
            N' END TRY BEGIN CATCH SET @failed += 1;',
            N' PRINT CONCAT(N''FAIL ', REPLACE(QUOTENAME(s.name) + N'.' + QUOTENAME(t.name), N'''', N''''''), N' ',
            REPLACE(cc.name, N'''', N''''''), N': '', ERROR_MESSAGE()); END CATCH END;'
        )
    FROM sys.check_constraints cc
    JOIN sys.tables  t ON t.object_id = cc.parent_object_id
    JOIN sys.schemas s ON s.schema_id = t.schema_id
    WHERE t.is_ms_shipped = 0 AND cc.is_disabled = 0
),
body AS (
    SELECT ord = ROW_NUMBER() OVER (ORDER BY sch, tbl, phase, oname), stmt
    FROM (SELECT * FROM ix_stmt UNION ALL SELECT * FROM ck_stmt) a
)
SELECT stmt
FROM (
    -- 有句子超過 sqlcmd -y 8000 的上限：第一行就 THROW，整批不執行
    SELECT -3 AS ord,
        CONCAT(N'THROW 50000, N''gen_indexes：有 ', COUNT(*),
               N' 句超過 8000 字元，sqlcmd 會截斷。請改用 SSMS 執行 gen_indexes.sql 並複製結果。'', 1;') AS stmt
    FROM body WHERE LEN(stmt) > 7990 HAVING COUNT(*) > 0
    UNION ALL
    -- 篩選索引需要這些選項；SET 在 EXEC 動態 SQL 時生效，但同批次的 FOR XML .value 是編譯期檢查，所以接 GO
    SELECT -2, N'SET ANSI_NULLS, ANSI_PADDING, ANSI_WARNINGS, ARITHABORT, CONCAT_NULL_YIELDS_NULL, QUOTED_IDENTIFIER ON; SET NUMERIC_ROUNDABORT OFF;'
    UNION ALL
    SELECT -1, N'GO'
    UNION ALL
    SELECT 0, N'SET NOCOUNT ON; DECLARE @added int = 0, @skipped int = 0, @failed int = 0, @sql nvarchar(max);'
    UNION ALL
    SELECT ord, stmt FROM body
    UNION ALL
    SELECT 2147483647,
        N'PRINT CONCAT(N''PK／UNIQUE／索引／CHECK 補齊完成：added='', @added, N'', skipped='', @skipped, N'', failed='', @failed);'
) x
ORDER BY ord;
