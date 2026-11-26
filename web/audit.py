"""Audit Pack: an Excel workbook that shows how every dashboard value was worked out (Joel, STPTM13000).

For the filters on screen, each value gets one column with:
  1. What the value is
  2. Value                         (what the dashboard shows)
  3. Source table(s)
  4. Columns used
  5. Explanation                   (how it was worked out, in plain words)
  6. SQL to check it yourself      (run after the 'SQL Setup' sheet, in SSMS on the bonus database)
  7. SQL result at export          (this program ran that SQL when the pack was made)
  8. Matches?                      (Excel formula comparing rows 2 and 7)

The 'SQL Setup' script builds temporary tables (#gt, #raw, #pay, #m2, #gangs, #participants, #crewlab, #lti,
#crewgang, #sick) with the same rules the dashboard uses (see docs/data_model.md). The short per-value queries
select from them.
"""
import io
from datetime import datetime

import pyodbc
from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from config import settings
from web import queries

FONT = "Arial"
NAVY, GOLD, GREY = "1A2744", "D4A017", "F2F4F7"
ROW_LABELS = ["What the value is", "Value", "Source table(s)", "Columns used",
              "Explanation (how the value was worked out)", "SQL to check it yourself",
              "SQL result at export", "Matches?"]
PROD_CODES = ("KA", "BF", "RX", "DR")
SAFETY_CODES = ("71", "71A", "71B", "71C")


def _q(items):
    return ", ".join("'" + str(i).replace("'", "''") + "'" for i in items)


def _have(prefixes):
    have = {}
    like = " OR ".join(f"TABLE_NAME LIKE '{p}2%'" for p in prefixes)
    for r in queries.rows(f"SELECT TABLE_NAME AS t, UPPER(COLUMN_NAME) AS c FROM INFORMATION_SCHEMA.COLUMNS WHERE {like}"):
        have.setdefault(r["t"].upper(), set()).add(r["c"])
    return have


def _crew_apply(p, alias):
    """The gang's crew in GANGLINKEARN<p>: the crew it is linked to most often (ties: the first crew name);
    '0' (section-average equipping) counts as no crew."""
    return (f"OUTER APPLY (SELECT TOP 1 RTRIM(l.CREW) AS CREW FROM GANGLINKEARN{p} l "
            f"WHERE UPPER(RTRIM(l.GANG)) = UPPER(RTRIM({alias}.GANG)) AND RTRIM(l.CREW) NOT IN ('', '0') "
            f"GROUP BY RTRIM(l.CREW) ORDER BY COUNT(*) DESC, RTRIM(l.CREW)) c")


# ---------------------------------------------------------------- SQL Setup script

PART_TEXT = ["BUSSUNIT", "MININGTYPE", "BONUSTYPE", "SECTION", "PERIOD", "GANG", "EMPLOYEE_NO", "WAGECODE",
             "WAGE_DESCRIPTION", "PROCESSCODE", "EMPLOYEETYPE", "GANGTYPE", "EMPLOYEESAFETYREPIND"]
PART_NUM = ["MONTHSHIFTS", "SHIFTS_WORKED", "AWOP_SHIFTS", "EMPLOYEEAWOPSHIFTS", "EMPLOYEEPARTICIPATIONRATE",
            "EMPLOYEESUPERVISIONRATE", "EMPLOYEESAFETYREPRATE", "EMPLOYEEFACTOR", "EMPLOYEEAWOPPERCENTAGE",
            "CREWSTOPINGBONUS", "CREWSAFETYBONUS", "EMPLOYEESTOPINGBONUS", "EMPLOYEESWEEPINGPENALTY", "EMPLOYEEMMPENALTY",
            "EMPLOYEEPRODUCTIONBONUS", "EMPLOYEEAWOPPENALTY", "EMPLOYEEPENALTY", "EMPLOYEEPRESAFETYBONUS",
            "EMPLOYEESAFETYAWOPPENALTY", "EMPLOYEESAFETYBONUS", "EMPLOYEESTOPETEAMBONUS", "EMPLOYEEDRILLERFINALBONUS",
            "EMPLOYEEEEQUIPPINGBONUS", "EQUIPPINGPRODUCTIONBONUS", "EQUIPPINGAWOPPENALTY", "EQUIPPINGPENALTY"]


def crewlab_sql(periods):
    """#crewlab (Labour Analysis): one row per employee per gang from PARTICIPANTSEARN<month> — the 'home' rows whose
    gang type is a stope team type (officials left out), with the gang's crew from GANGLINKEARN<month>.
    #lti: each gang-link gang's lost-time injuries (GANGLINKEARN<month>.GANGLTI: L1 = one)."""
    have = _have(["PARTICIPANTSEARN", "GANGLINKEARN"])
    scope = ", ".join(f"'{t}'" for t in sorted(queries.SCOPE))
    nums = ["EMPLOYEESAFETYREPIND", "SHIFTS_WORKED", "AWOP_SHIFTS", "MONTHSHIFTS", "EMPLOYEESTOPETEAMBONUS",
            "EMPLOYEEEEQUIPPINGBONUS", "EMPLOYEEDRILLERFINALBONUS", "EMPLOYEESAFETYBONUS", "EMPLOYEEAWOPPENALTY",
            "EMPLOYEESAFETYAWOPPENALTY"]
    parts, lti, glab = [], [], []
    for p in periods:
        cols = have.get(f"PARTICIPANTSEARN{p}")
        lcols = have.get(f"GANGLINKEARN{p}", set())
        if cols and "CREW" in lcols:
            sel = ", ".join(f"ISNULL(TRY_CAST(x.{c} AS float), 0) AS {c}" if c in cols else f"CAST(0 AS float) AS {c}" for c in nums)
            parts.append(f"SELECT '{p}' AS PERIOD, RTRIM(x.SECTION) AS SECTION, c.CREW, UPPER(RTRIM(x.GANG)) AS GANG, "
                         f"UPPER(RTRIM(x.GANGTYPE)) AS GANGTYPE, RTRIM(x.WAGECODE) AS WAGECODE, RTRIM(x.WAGE_DESCRIPTION) AS WAGE_DESCRIPTION, "
                         f"RTRIM(x.EMPLOYEE_NO) AS EMPLOYEE_NO, {sel}\n    FROM PARTICIPANTSEARN{p} x {_crew_apply(p, 'x')}\n"
                         f"    WHERE RTRIM(x.EMPLOYEETYPE) <> '1 - OFFICIALS' AND UPPER(RTRIM(x.GANGTYPE)) IN ({scope}) AND c.CREW IS NOT NULL")
        if "CREW" in lcols and "GANGLTI" in lcols:
            lti.append(f"SELECT '{p}', MAX(RTRIM(g.SECTION)), UPPER(RTRIM(g.GANG)), MAX(UPPER(RTRIM(g.GANGTYPE))), MAX(c.CREW), "
                       f"MAX(CASE WHEN RTRIM(g.GANGLTI) LIKE 'L[0-9]%' THEN TRY_CAST(SUBSTRING(RTRIM(g.GANGLTI), 2, 5) AS float) "
                       f"ELSE ISNULL(TRY_CAST(RTRIM(g.GANGLTI) AS float), 0) END) "
                       f"FROM GANGLINKEARN{p} g {_crew_apply(p, 'g')} GROUP BY UPPER(RTRIM(g.GANG))")
        if {"GANGSHIFTS", "MONTHSHIFTS", "CREW"} <= lcols:
            glab.append(f"SELECT '{p}', MAX(RTRIM(g.SECTION)), UPPER(RTRIM(g.GANG)), MAX(UPPER(RTRIM(g.GANGTYPE))), MAX(c.CREW), "
                        f"ROUND(MAX(TRY_CAST(g.GANGSHIFTS AS float)) / NULLIF(MAX(TRY_CAST(g.MONTHSHIFTS AS float)), 0), 0) "
                        f"FROM GANGLINKEARN{p} g {_crew_apply(p, 'g')} GROUP BY UPPER(RTRIM(g.GANG))")
    empty = ", ".join(["CAST(NULL AS varchar(6)) AS PERIOD", "CAST(NULL AS varchar(50)) AS SECTION", "CAST(NULL AS varchar(100)) AS CREW",
                       "CAST(NULL AS varchar(50)) AS GANG", "CAST(NULL AS varchar(50)) AS GANGTYPE", "CAST(NULL AS varchar(50)) AS WAGECODE",
                       "CAST(NULL AS varchar(100)) AS WAGE_DESCRIPTION", "CAST(NULL AS varchar(50)) AS EMPLOYEE_NO"]
                      + [f"CAST(0 AS float) AS {c}" for c in nums])
    body = "\nUNION ALL\n".join(parts) or f"SELECT {empty} WHERE 1 = 0"
    lti_body = "\n    UNION ALL ".join(lti)
    glab_body = "\n    UNION ALL ".join(glab)
    sick_expr = " + ".join(f"CASE WHEN RTRIM(b.DAY{i}) COLLATE Latin1_General_CS_AS IN ({queries.SICK_CODES}) THEN 1 ELSE 0 END"
                           for i in range(45))
    return f"""
-- 7. #crewlab (Labour Analysis): the participants' home rows — no officials, stope team gang types only, and the gang's
--    crew from GANGLINKEARN<month> (the crew it is linked to most often; section-average equipping gangs have no crew).
--    One row per employee per gang. Shifts and bonus are text -> float. Production = KA + RX + BF.
IF OBJECT_ID('tempdb..#crewlab') IS NOT NULL DROP TABLE #crewlab;
SELECT * INTO #crewlab FROM (
{body}
) x;
-- 8. #lti: lost-time injuries per gang-link gang per month (GANGLTI: 'L1' = one LTI; 'D1'..'D4' are dressing cases, not LTIs).
IF OBJECT_ID('tempdb..#lti') IS NOT NULL DROP TABLE #lti;
SELECT PERIOD, SECTION, GANG, GANGTYPE, CREW, IND INTO #lti FROM (
    SELECT CAST(NULL AS varchar(6)) AS PERIOD, CAST(NULL AS varchar(50)) AS SECTION, CAST(NULL AS varchar(50)) AS GANG,
           CAST(NULL AS varchar(50)) AS GANGTYPE, CAST(NULL AS varchar(100)) AS CREW, CAST(NULL AS float) AS IND WHERE 1 = 0
    {("UNION ALL " + lti_body) if lti_body else ""}
) x;
-- 10. #sick: sick-leave days per person per gang from the attendance register (BONUSSHIFTS, DAY0..DAY44), only the
--     row of each person's own section. Codes are case-sensitive (Harmony attendance codes):
--     C, S, c, s (sick), f, F (TB), m, M (mine accident sick / hospital), p (sick OHC PD 449), 2, 7 (covid sick).
--     (Run after step 7, which builds #crewlab.)
IF OBJECT_ID('tempdb..#sick') IS NOT NULL DROP TABLE #sick;
SELECT RTRIM(b.PERIOD) AS PERIOD, RTRIM(b.SECTION) AS SECTION, UPPER(RTRIM(b.GANG)) AS GANG, RTRIM(b.EMPLOYEE_NO) AS EMPLOYEE_NO,
       {sick_expr} AS SICK
INTO #sick FROM BONUSSHIFTS b
WHERE RTRIM(b.PERIOD) IN ({_q(periods)})
  AND EXISTS (SELECT 1 FROM #crewlab x WHERE x.PERIOD = RTRIM(b.PERIOD) AND x.EMPLOYEE_NO = RTRIM(b.EMPLOYEE_NO)
              AND x.GANG = UPPER(RTRIM(b.GANG)) AND x.SECTION = RTRIM(b.SECTION));
-- 9. #crewgang: labour of every gang-link gang as the bonus system counts it = GANGSHIFTS ÷ MONTHSHIFTS, rounded.
IF OBJECT_ID('tempdb..#crewgang') IS NOT NULL DROP TABLE #crewgang;
SELECT PERIOD, SECTION, GANG, GANGTYPE, CREW, LABOUR INTO #crewgang FROM (
    SELECT CAST(NULL AS varchar(6)) AS PERIOD, CAST(NULL AS varchar(50)) AS SECTION, CAST(NULL AS varchar(50)) AS GANG,
           CAST(NULL AS varchar(50)) AS GANGTYPE, CAST(NULL AS varchar(100)) AS CREW, CAST(NULL AS float) AS LABOUR WHERE 1 = 0
    {("UNION ALL " + glab_body) if glab_body else ""}
) x;
"""


def participants_sql(periods):
    """#participants: PARTICIPANTSEARN<month> for every chosen month, one row per employee per gang (home rows).
    Older months lack some columns - those come through as NULL. Numbers are stored as text, so they are converted."""
    have = _have(["PARTICIPANTSEARN"])
    parts = []
    for p in periods:
        cols = have.get(f"PARTICIPANTSEARN{p}")
        if not cols:
            continue
        sel = [f"RTRIM({c}) AS {c}" if c in cols else f"CAST(NULL AS varchar(100)) AS {c}" for c in PART_TEXT]
        sel += [f"TRY_CAST({c} AS float) AS {c}" if c in cols else f"CAST(NULL AS float) AS {c}" for c in PART_NUM]
        cond = " OR ".join(f"ISNULL(TRY_CAST({c} AS float), 0) <> 0" for c in
                           ("EMPLOYEESTOPETEAMBONUS", "EMPLOYEEEEQUIPPINGBONUS", "EMPLOYEEDRILLERFINALBONUS",
                            "EMPLOYEESAFETYBONUS") if c in cols) or "1 = 0"
        parts.append(f"SELECT {', '.join(sel)}\n    FROM PARTICIPANTSEARN{p}\n"
                     f"    WHERE RTRIM(EMPLOYEETYPE) <> '1 - OFFICIALS' AND RTRIM(GANGTYPE) NOT IN ('', '0') AND ({cond})")
    body = "\nUNION ALL\n".join(parts) if parts else "SELECT " + ", ".join(
        [f"CAST(NULL AS varchar(100)) AS {c}" for c in PART_TEXT] + [f"CAST(NULL AS float) AS {c}" for c in PART_NUM]) + " WHERE 1 = 0"
    return f"""
-- 6. #participants: the bonus calculation's employee rows (PARTICIPANTSEARN<month>) for the chosen months,
--    officials excluded, only home rows (a real gang type) with a stope team, equipping, driller or safety bonus.
--    EMPLOYEESTOPETEAMBONUS = payroll KA, EMPLOYEEEEQUIPPINGBONUS = RX, EMPLOYEEDRILLERFINALBONUS = BF, EMPLOYEESAFETYBONUS = 71.
--    Order for viewing: SELECT * FROM #participants ORDER BY PERIOD, SECTION, GANG;
IF OBJECT_ID('tempdb..#participants') IS NOT NULL DROP TABLE #participants;
SELECT * INTO #participants FROM (
{body}
) x;
"""


def _m2_select(p, cols):
    if "WORKPLACETOTALSTOPESQM" in cols:
        extra = "MAX(ISNULL(TRY_CAST(WORKPLACEEXTRAM2 AS float), 0))" if "WORKPLACEEXTRAM2" in cols else "0"
        expr = ("MAX(ISNULL(TRY_CAST(WORKPLACETOTALSTOPESQM AS float), 0)) + MAX(ISNULL(TRY_CAST(WORKPLACETOTALLEDGESQM AS float), 0)) + "
                + extra)
    else:
        expr = "MAX(ISNULL(TRY_CAST(WORKPLACETOTALSQM AS float), 0))"
    return f"SELECT '{p}', RTRIM(SECTION), RTRIM(WORKPLACE), {expr} FROM PRODUCTIONEARN{p} GROUP BY SECTION, WORKPLACE"


def setup_sql(periods, participant_periods=None):
    """Script that builds the temporary tables every check query reads from."""
    have = _have(["PRODUCTIONEARN"])
    gl = "\n".join(
        f"    UNION ALL SELECT '{p}', UPPER(RTRIM(GANG)), MAX(RTRIM(GANGTYPE)), 1 FROM GANGLINKEARN{p} GROUP BY UPPER(RTRIM(GANG))\n"
        f"    UNION ALL SELECT '{p}', UPPER(RTRIM(GANG)), MAX(RTRIM(GANGTYPE)), 2 FROM PARTICIPANTSEARN{p} "
        f"WHERE RTRIM(GANGTYPE) NOT IN ('', '0') GROUP BY UPPER(RTRIM(GANG))"
        for p in periods)
    m2 = "\n    UNION ALL ".join(_m2_select(p, have.get(f"PRODUCTIONEARN{p}", set())) for p in periods)
    gangs = "\n    UNION ALL ".join(
        f"SELECT '{p}', UPPER(RTRIM(GANG)), MAX(RTRIM(SECTION)), MAX(RTRIM(GANGTYPE)) FROM GANGLINKEARN{p} GROUP BY UPPER(RTRIM(GANG))"
        for p in periods)
    links = "\n    UNION ALL ".join(
        f"SELECT DISTINCT '{p}', UPPER(RTRIM(GANG)), RTRIM(WORKPLACE) FROM GANGLINKEARN{p}" for p in periods)
    return f"""-- Joel Audit Pack: SQL Setup. Run this whole script first (SSMS, database {settings.DB_NAME}),
-- then run any value's check query in the same query window.
SET NOCOUNT ON;
IF OBJECT_ID('tempdb..#gt') IS NOT NULL DROP TABLE #gt;
IF OBJECT_ID('tempdb..#raw') IS NOT NULL DROP TABLE #raw;
IF OBJECT_ID('tempdb..#pay') IS NOT NULL DROP TABLE #pay;
IF OBJECT_ID('tempdb..#m2') IS NOT NULL DROP TABLE #m2;
IF OBJECT_ID('tempdb..#gangs') IS NOT NULL DROP TABLE #gangs;
IF OBJECT_ID('tempdb..#links') IS NOT NULL DROP TABLE #links;

-- 1. Gang -> gang type. Priority 1 = that month's gang-link table, 2 = that month's participants table
--    (its own GANGTYPE, '0' = not a home row), 3 = GANGLINK history (any month, nearest month wins).
SELECT PERIOD, GANG, GANGTYPE, PRIO,
       TRY_CAST(LEFT(PERIOD, 4) AS int) * 12 + TRY_CAST(RIGHT(PERIOD, 2) AS int) AS MONTHNO
INTO #gt FROM (
    SELECT CAST(NULL AS varchar(6)) AS PERIOD, CAST(NULL AS varchar(50)) AS GANG,
           CAST(NULL AS varchar(50)) AS GANGTYPE, 0 AS PRIO WHERE 1 = 0
{gl}
    UNION ALL SELECT RTRIM(PERIOD), UPPER(RTRIM(GANG)), MAX(RTRIM(GANGTYPE)), 3 FROM GANGLINK GROUP BY RTRIM(PERIOD), UPPER(RTRIM(GANG))
) x;

-- 2. Payroll rows for the months, per employee / gang / code / sign.
--    TABLENAME = the bonus calculation that produced the payment: MINERSEARN = miners (DR, 71B and the stores /
--    equipping miners' KA and RX), PARTICIPANTSEARN = the stope team crews (KA, BF, RX, 71, 71C).
SELECT RTRIM(PERIOD) AS PERIOD, RTRIM(SECTION) AS SECTION, RTRIM(GANG) AS GANG, RTRIM(EARNINGSCODE) AS CODE,
       RTRIM(EMPLOYEE_NO) AS EMP, RTRIM(EARNINGSSIGN) AS SIGN, RTRIM(TABLENAME) AS TBL,
       SUM(TRY_CAST(EARNINGSVALUE AS float)) AS VALUE
INTO #raw FROM PAYROLL
WHERE RTRIM(PERIOD) IN ({_q(periods)})
GROUP BY PERIOD, SECTION, GANG, EARNINGSCODE, EMPLOYEE_NO, EARNINGSSIGN, TABLENAME;

-- 3. Each payroll row with its kind and gang type.
--    KIND: 'recovery' = GANG starts with RECOVERY (repays an earlier month's overpayment, not this
--    month's bonus); 'gross' = positive send; 'correction' = negative send for this month.
--    Corrections on gang 'Dummy' and recoveries get the gang of the same employee's positive send
--    this month (same section + code first, then same section, then same code, then any; largest
--    send wins); failing that, the employee's gang in their latest earlier month.
--    Rows from the miners' calculation (TBL = 'MINERSEARN') are type MINERS.
SELECT r.PERIOD, r.SECTION, r.CODE, r.EMP, r.VALUE, k.KIND, g.RGANG,
       CASE WHEN r.TBL = 'MINERSEARN' THEN 'MINERS' ELSE ISNULL(t.GANGTYPE, 'UNMAPPED') END AS GANGTYPE,
       CASE WHEN r.CODE IN ({_q(PROD_CODES)}) THEN 'production'
            WHEN r.CODE IN ({_q(SAFETY_CODES)}) THEN 'safety' ELSE 'other' END AS COMPONENT
INTO #pay
FROM #raw r
CROSS APPLY (SELECT CASE WHEN r.GANG LIKE 'RECOVERY%' THEN 'recovery'
                         WHEN r.SIGN = '+' THEN 'gross' ELSE 'correction' END AS KIND) k
OUTER APPLY (SELECT TOP 1 h.GANG FROM #raw h
             WHERE (r.GANG = 'Dummy' OR r.GANG LIKE 'RECOVERY%') AND r.TBL <> 'MINERSEARN'
               AND h.PERIOD = r.PERIOD AND h.EMP = r.EMP AND h.SIGN = '+'
               AND h.GANG <> 'Dummy' AND h.GANG NOT LIKE 'RECOVERY%'
             ORDER BY CASE WHEN h.SECTION = r.SECTION AND h.CODE = r.CODE THEN 0
                           WHEN h.SECTION = r.SECTION THEN 1 WHEN h.CODE = r.CODE THEN 2 ELSE 3 END,
                      h.VALUE DESC) home
OUTER APPLY (SELECT TOP 1 MAX(RTRIM(p.GANG)) AS GANG FROM PAYROLL p
             WHERE (r.GANG = 'Dummy' OR r.GANG LIKE 'RECOVERY%') AND home.GANG IS NULL
               AND r.TBL <> 'MINERSEARN'
               AND RTRIM(p.EMPLOYEE_NO) = r.EMP AND RTRIM(p.PERIOD) < r.PERIOD AND RTRIM(p.EARNINGSSIGN) = '+'
               AND p.GANG NOT LIKE 'RECOVERY%' AND RTRIM(p.GANG) <> 'Dummy'
             GROUP BY RTRIM(p.PERIOD) ORDER BY RTRIM(p.PERIOD) DESC) prior
CROSS APPLY (SELECT CASE WHEN (r.GANG = 'Dummy' OR r.GANG LIKE 'RECOVERY%') AND r.TBL <> 'MINERSEARN'
                         THEN COALESCE(home.GANG, prior.GANG, r.GANG) ELSE r.GANG END AS RGANG) g
OUTER APPLY (SELECT TOP 1 x.GANGTYPE FROM #gt x
             WHERE x.GANG = UPPER(g.RGANG) AND (x.PERIOD = r.PERIOD OR x.PRIO = 3)
             ORDER BY CASE WHEN x.PERIOD = r.PERIOD THEN x.PRIO ELSE 9 END,
                      ABS(x.MONTHNO - (TRY_CAST(LEFT(r.PERIOD, 4) AS int) * 12 + TRY_CAST(RIGHT(r.PERIOD, 2) AS int))),
                      x.MONTHNO DESC) t;

-- 4. Actual m2: one value per workplace per month (the survey import repeats some rows, so MAX): the survey m2
--    before the stoping-width factor = WORKPLACETOTALSTOPESQM + WORKPLACETOTALLEDGESQM + WORKPLACEEXTRAM2
--    (authorised reef reclamation units, paid as m2). Months before 202108 only have WORKPLACETOTALSQM (no factors then).
SELECT PERIOD, SECTION, WORKPLACE, M2 INTO #m2 FROM (
    SELECT CAST(NULL AS varchar(6)) AS PERIOD, CAST(NULL AS varchar(50)) AS SECTION,
           CAST(NULL AS varchar(50)) AS WORKPLACE, CAST(NULL AS float) AS M2 WHERE 1 = 0
    UNION ALL {m2}
) x;

-- 5. Gang-linked gangs per month: section, type and gang m2 = the actual m2 of the workplaces the gang is linked to.
--    Joel has no production call, so there is no planned m2.
SELECT PERIOD, GANG, WORKPLACE INTO #links FROM (
    SELECT CAST(NULL AS varchar(6)) AS PERIOD, CAST(NULL AS varchar(50)) AS GANG, CAST(NULL AS varchar(50)) AS WORKPLACE WHERE 1 = 0
    UNION ALL {links}
) x;
SELECT g.PERIOD, g.GANG, g.SECTION, g.GANGTYPE,
       ISNULL((SELECT SUM(m.M2) FROM #links l JOIN #m2 m ON m.PERIOD = l.PERIOD AND m.WORKPLACE = l.WORKPLACE
               WHERE l.PERIOD = g.PERIOD AND l.GANG = g.GANG), 0) AS GANG_M2
INTO #gangs FROM (
    SELECT CAST(NULL AS varchar(6)) AS PERIOD, CAST(NULL AS varchar(50)) AS GANG, CAST(NULL AS varchar(50)) AS SECTION,
           CAST(NULL AS varchar(50)) AS GANGTYPE WHERE 1 = 0
    UNION ALL {gangs}
) g;
""" + participants_sql(participant_periods or periods) + crewlab_sql(participant_periods or periods)


# ---------------------------------------------------------------- check queries

def _where(periods, sections, types=None, *extra):
    w = [f"PERIOD IN ({_q(periods)})"]
    if sections:
        w.append(f"SECTION IN ({_q(sections)})")
    if types is not None:
        w.append(f"GANGTYPE IN ({_q(types)})")
    w.extend(extra)
    return " AND ".join(w)


def _bonus_sql(periods, sections, types, component=None, kind="earned"):
    extra = ["KIND = 'recovery'"] if kind == "recovery" else ["KIND <> 'recovery'"]
    if component:
        extra.append(f"COMPONENT = '{component}'")
    return f"SELECT ROUND(SUM(VALUE), 2) AS value FROM #pay WHERE {_where(periods, sections, types, *extra)};"


def _m2_sql(periods, sections):
    return f"SELECT ROUND(SUM(M2), 2) AS value FROM #m2 WHERE {_where(periods, sections)};"


# ---------------------------------------------------------------- workbook

class Sheet:
    """One sheet laid out as the agreed template: one column per value, rows 1-8 as ROW_LABELS."""

    def __init__(self, wb, title):
        self.ws = wb.create_sheet(title)
        self.col = 0

    def add(self, what, value, tables, columns, explanation, sql=None, sql_result=None, number_format="#,##0.00",
            formula_note=None):
        self.col += 1
        c = self.col
        ws = self.ws
        ws.cell(1, c, what)
        cell = ws.cell(2, c, value)
        cell.number_format = number_format
        if formula_note:
            cell.comment = Comment(formula_note, "Audit Pack")
        ws.cell(3, c, tables)
        ws.cell(4, c, columns)
        ws.cell(5, c, explanation)
        ws.cell(6, c, sql or "Worked out from the values in this sheet (see the Excel formula in row 2).")
        if sql is not None:
            r = ws.cell(7, c, sql_result)
            r.number_format = number_format
            letter = get_column_letter(c)
            ws.cell(8, c, f'=IF(ISNUMBER({letter}7),IF(ABS({letter}2-{letter}7)<=0.01,"YES","NO - check"),"n/a")')
        else:
            ws.cell(7, c, "—")
            ws.cell(8, c, "Formula" if isinstance(value, str) and value.startswith("=") else "n/a")
        return get_column_letter(c)


def _style(ws, ncols):
    thin = Side(style="thin", color="C9CED8")
    for r in range(1, 9):
        for c in range(1, ncols + 1):
            cell = ws.cell(r, c)
            cell.font = Font(name=FONT, size=9)
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = Border(top=thin, bottom=thin, left=thin, right=thin)
            if r == 1:
                cell.font = Font(name=FONT, size=10, bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor=NAVY)
            elif r == 2:
                cell.font = Font(name=FONT, size=11, bold=True)
                cell.fill = PatternFill("solid", fgColor="FFF3CD")
            elif r == 6:
                cell.font = Font(name="Consolas", size=8)
                cell.fill = PatternFill("solid", fgColor=GREY)
            elif r == 8:
                cell.font = Font(name=FONT, size=10, bold=True)
    for c in range(1, ncols + 1):
        ws.column_dimensions[get_column_letter(c)].width = 46
    for r, h in {1: 32, 2: 22, 3: 40, 4: 70, 5: 150, 6: 110, 7: 20, 8: 18}.items():
        ws.row_dimensions[r].height = h
    ws.freeze_panes = "A2"


def build_audit_pack(f):
    periods = list(f.periods)
    prev_f = f.previous()
    prev_periods = list(prev_f.periods) if prev_f else []
    all_periods = sorted(set(periods) | set(prev_periods))
    sections = sorted(f.sections)
    types = sorted(t for t in queries.SCOPE if f.type_ok(t))
    scope = sorted(queries.SCOPE)

    setup = setup_sql(all_periods, participant_periods=periods)
    conn = pyodbc.connect(settings.odbc_connection_string(), autocommit=True)
    cur = conn.cursor()
    cur.execute(setup)
    while cur.nextset():
        pass

    def run(sql):
        cur.execute(sql)
        row = cur.fetchone()
        return float(row[0]) if row and row[0] is not None else 0.0

    k = queries.kpis(f)
    cur_k, prev_k = k["current"], k["previous"]
    n = len(periods)
    filt = (f"Months {periods[0]}–{periods[-1]} ({n}); sections: {', '.join(sections) or 'all'}; "
            f"gang types: {', '.join(types)}")
    plist = ", ".join(periods)

    wb = Workbook()
    readme = wb.active
    readme.title = "Read Me"

    # ── Headline values ──
    s = Sheet(wb, "Headline Values")
    PAY = "PAYROLL (what payroll actually paid), with gang types from GANGLINKEARN<month>, PARTICIPANTSEARN<month>, GANGLINK"
    PAYCOLS = ("PAYROLL: PERIOD, SECTION, GANG, EMPLOYEE_NO, EARNINGSCODE, EARNINGSSIGN, EARNINGSVALUE, TABLENAME; "
               "gang tables: GANG, GANGTYPE, PERIOD")
    BONUS_RULES = ("Recoveries (GANG starts with RECOVERY) are left out: they repay earlier months' overpayments. "
                   "Corrections booked on gang 'Dummy' are given the gang of the same employee's positive send that month. "
                   "Gang type comes from that month's gang-link table, else the participants table, else GANGLINK history.")
    c_m2 = s.add("Total m² (survey)", cur_k["m2"], f"PRODUCTIONEARN<month> for months {plist}",
                 "WORKPLACE, SECTION, WORKPLACETOTALSTOPESQM, WORKPLACETOTALLEDGESQM, WORKPLACEEXTRAM2 (before 202108: WORKPLACETOTALSQM)",
                 "Square metres measured by Survey, before the stoping-width factor: stope + ledge m² + authorised reef-reclamation "
                 "units (paid as m², Note for the Record 18 March 2025). The survey import repeats some workplaces, so the largest "
                 "value per workplace per month is taken once, then added up. m² is not split by gang type.",
                 _m2_sql(periods, sections), run(_m2_sql(periods, sections)), "#,##0.0")
    c_prod = s.add("Production bonus paid (codes KA, BF, RX)", cur_k["production"], PAY, PAYCOLS,
                   "Sum of EARNINGSVALUE for codes KA (stope team), BF (driller) and RX (equipping) from the participants' "
                   "calculation, paid to the selected stope team gang types: positive sends plus same-month corrections. " + BONUS_RULES,
                   _bonus_sql(periods, sections, types, "production"),
                   run(_bonus_sql(periods, sections, types, "production")))
    c_safe = s.add("Safety bonus paid (codes 71, 71C)", cur_k["safety"], PAY, PAYCOLS,
                   "Sum of EARNINGSVALUE for codes 71 / 71C (safety bonus) paid to the selected stope team gang types. " + BONUS_RULES,
                   _bonus_sql(periods, sections, types, "safety"), run(_bonus_sql(periods, sections, types, "safety")))
    c_bonus = s.add("Stope Team Bonus (dashboard card)", f"={c_prod}2+{c_safe}2", PAY, PAYCOLS,
                    "Production bonus + safety bonus (the two columns to the left). The SQL adds up all the codes in one go.",
                    _bonus_sql(periods, sections, types), run(_bonus_sql(periods, sections, types)),
                    formula_note="Formula: production + safety")
    s.add("Recoveries held back (not part of the bonus)", cur_k["recoveries"], PAY, PAYCOLS,
          "Rows whose GANG starts with RECOVERY: money held back from people's pay this month to repay earlier "
          "overpayments (I-Recover, max 50% of the next bonus). Attributed to the employee's gang this month (else their latest earlier gang).",
          _bonus_sql(periods, sections, types, kind="recovery"),
          run(_bonus_sql(periods, sections, types, kind="recovery")))
    miners_sql = f"SELECT ROUND(SUM(VALUE), 2) AS value FROM #pay WHERE {_where(periods, sections, ['MINERS'], "KIND <> 'recovery'")};"
    s.add("Excluded: stoping miners (PAYROLL rows with TABLENAME = MINERSEARN)", cur_k["excluded_miners"], "PAYROLL",
          "TABLENAME, EARNINGSCODE, EARNINGSVALUE, GANG, SECTION, PERIOD",
          "Paid from the miners' own calculation (MINERSEARN): DR stope miners (4 × the crew bonus, capped), their safety "
          "bonus 71B and the stores / equipping miners' KA and RX. Shown on the dashboard as a note only.",
          miners_sql, run(miners_sql))
    other_sql = (f"SELECT ROUND(SUM(VALUE), 2) AS value FROM #pay WHERE "
                 f"{_where(periods, sections, None, "KIND <> 'recovery'", "GANGTYPE <> 'MINERS'", f'GANGTYPE NOT IN ({_q(scope)})')};")
    s.add("Excluded: other payments (gangs with no stope team gang type)", cur_k["excluded_other"], PAY, PAYCOLS,
          "Participant payments to gangs whose type is not one of the five stope team types (normally nil at Joel).",
          other_sql, run(other_sql))
    gang_sql = (f"SELECT ROUND(COUNT(*) * 1.0 / {n}, 4) AS value FROM #gangs WHERE "
                f"{_where(periods, sections, types)};")
    s.add("Gang count / month", cur_k["gangs"], f"GANGLINKEARN<month> for months {plist}", "GANG, SECTION, GANGTYPE",
          "Number of gang-linked gangs of the selected types, counted each month, averaged over the months.",
          gang_sql, run(gang_sql), "#,##0.0")
    brk_sql = (f"SELECT ROUND(COUNT(*) * 1.0 / {n}, 4) AS value FROM #gangs WHERE "
               f"{_where(periods, sections, ['STOPE BREAKING'], 'GANG_M2 > 0')};")
    c_brk = s.add("Breaking gangs / month (with m²)", cur_k["breaking_gangs"], f"GANGLINKEARN<month>, PRODUCTIONEARN<month> for months {plist}",
                  "GANG, SECTION, GANGTYPE, WORKPLACE; survey m² of the linked workplaces",
                  "Stope-breaking gangs whose linked workplaces had some actual m², counted each month and averaged.",
                  brk_sql, run(brk_sql), "#,##0.0")
    s.add("Avg m² / breaking gang", f"=({c_m2}2/{n})/{c_brk}2", "From the columns in this sheet", "—",
          f"(Total m² ÷ {n} months) ÷ breaking gangs per month.", number_format="#,##0.0",
          formula_note="Formula: (Total m2 / months) / breaking gangs per month")
    s.add("R / m²", f"={c_bonus}2/{c_m2}2", "From the columns in this sheet", "—",
          "Stope Team Bonus ÷ Total m².", formula_note="Formula: Stope Team Bonus / Total m2")
    s.add("Planned m² (production call)", "n/a", "—", "—",
          "Not available at Joel: the Joel stoping bonus (JC_202505_STOPE_REV02) has no production call — the bonus is looked up "
          "from the crew's m² per person in Appendix I / II — so the bonus system stores no planned m². Achievement is n/a too.",
          number_format="@")
    s.add("Periods", n, "PAYROLL + the four monthly snapshot tables", "PERIOD",
          f"Months in the selected range: {plist}. A month counts once payroll has paid something for it and its four "
          "monthly tables (PARTICIPANTSEARN, MINERSEARN, PRODUCTIONEARN, GANGLINKEARN) exist."
          + (f" Partially paid: {', '.join(cur_k['partial_periods'])}." if cur_k["partial_periods"] else ""),
          number_format="0")
    if prev_k:
        pp = ", ".join(prev_periods)
        p_m2 = s.add(f"Total m² — previous window ({prev_periods[0]}–{prev_periods[-1]})", prev_k["m2"],
                     "PRODUCTIONEARN<month>", "WORKPLACE, SECTION, survey m² columns",
                     f"Same as Total m², for the {len(prev_periods)} months before the selected range ({pp}).",
                     _m2_sql(prev_periods, sections), run(_m2_sql(prev_periods, sections)), "#,##0.0")
        s.add("Total m² — change vs previous window", f"={c_m2}2/{p_m2}2-1", "From the columns in this sheet", "—",
              "Total m² ÷ previous window's m² − 1.", number_format="0.0%",
              formula_note="Formula: current / previous - 1")
        p_bonus = s.add(f"Stope Team Bonus — previous window ({prev_periods[0]}–{prev_periods[-1]})", prev_k["bonus"], PAY, PAYCOLS,
                        "Same as Stope Team Bonus, for the previous window. " + BONUS_RULES,
                        _bonus_sql(prev_periods, sections, types), run(_bonus_sql(prev_periods, sections, types)))
        s.add("Stope Team Bonus — change vs previous window", f"={c_bonus}2/{p_bonus}2-1", "From the columns in this sheet", "—",
              "Stope Team Bonus ÷ previous window's bonus − 1.", number_format="0.0%",
              formula_note="Formula: current / previous - 1")
        s.add("R / m² — previous window", f"={p_bonus}2/{p_m2}2", "From the columns in this sheet", "—",
              "Previous window's bonus ÷ previous window's m².", formula_note="Formula: previous bonus / previous m2")
    _style(s.ws, s.col)

    # ── By section ──
    s = Sheet(wb, "By Section")
    secs = sections or sorted({w["section"] for p in periods for w in queries.period_facts(p)["workplaces"]}
                              | {r["section"] for p in periods for r in queries.period_facts(p)["payroll"]
                                 if r["kind"] != "recovery" and r["gang_type"] in queries.SCOPE})
    for sec in secs:
        sf = queries.Filters(f.start, f.end, [sec], f.gang_types)
        sk = queries.kpis(sf)["current"]
        cm = s.add(f"{sec}: m²", sk["m2"], "PRODUCTIONEARN<month>", "WORKPLACE, SECTION, survey m² columns",
                   f"Actual m² for section {sec} (largest survey m² per workplace per month, added up)."
                   + (" S_AVG is the section-average equipping crews: no m² of their own." if sec == queries.SAVG else ""),
                   _m2_sql(periods, [sec]), run(_m2_sql(periods, [sec])), "#,##0.0")
        cp = s.add(f"{sec}: production bonus (KA, BF, RX)", sk["production"], PAY, PAYCOLS,
                   f"Codes KA, BF, RX paid under section {sec} (PAYROLL.SECTION) to the selected gang types. " + BONUS_RULES,
                   _bonus_sql(periods, [sec], types, "production"), run(_bonus_sql(periods, [sec], types, "production")))
        cs = s.add(f"{sec}: safety bonus (71)", sk["safety"], PAY, PAYCOLS,
                   f"Codes 71 / 71C paid under section {sec} to the selected gang types.",
                   _bonus_sql(periods, [sec], types, "safety"), run(_bonus_sql(periods, [sec], types, "safety")))
        cb = s.add(f"{sec}: total bonus", f"={cp}2+{cs}2", PAY, PAYCOLS, "Production + safety for the section.",
                   _bonus_sql(periods, [sec], types), run(_bonus_sql(periods, [sec], types)),
                   formula_note="Formula: production + safety")
        s.add(f"{sec}: R / m²", f"=IF({cm}2=0,0,{cb}2/{cm}2)", "From the columns in this sheet", "—",
              "Section bonus ÷ section m² (0 when the section has no m²).", formula_note="Formula: total bonus / m2")
    _style(s.ws, s.col)

    # ── By gang type ──
    s = Sheet(wb, "By Gang Type")
    for t in types:
        tf = queries.Filters(f.start, f.end, f.sections, [t])
        tk = queries.kpis(tf)["current"]
        cp = s.add(f"{t}: production bonus (KA, BF, RX)", tk["production"], PAY, PAYCOLS,
                   f"Codes KA, BF, RX paid to gangs of type {t}. " + BONUS_RULES,
                   _bonus_sql(periods, sections, [t], "production"), run(_bonus_sql(periods, sections, [t], "production")))
        cs = s.add(f"{t}: safety bonus (71)", tk["safety"], PAY, PAYCOLS, f"Codes 71 / 71C paid to gangs of type {t}.",
                   _bonus_sql(periods, sections, [t], "safety"), run(_bonus_sql(periods, sections, [t], "safety")))
        s.add(f"{t}: total bonus", f"={cp}2+{cs}2", PAY, PAYCOLS, "Production + safety for the gang type.",
              _bonus_sql(periods, sections, [t]), run(_bonus_sql(periods, sections, [t])),
              formula_note="Formula: production + safety")
    _style(s.ws, s.col)

    # ── By month ──
    s = Sheet(wb, "By Month")
    for p in periods:
        pk = queries.kpis(queries.Filters(p, p, f.sections, f.gang_types))["current"]
        note = " Partially paid: payroll is still sending this month." if pk["partial_periods"] else ""
        s.add(f"{p}: m²", pk["m2"], f"PRODUCTIONEARN{p}", "WORKPLACE, SECTION, survey m² columns",
              f"Actual m² for {p}." + note, _m2_sql([p], sections), run(_m2_sql([p], sections)), "#,##0.0")
        s.add(f"{p}: stope team bonus", pk["bonus"], PAY, PAYCOLS,
              f"Production (KA, BF, RX) + safety (71) paid for {p} to the selected gang types." + note + " " + BONUS_RULES,
              _bonus_sql([p], sections, types), run(_bonus_sql([p], sections, types)))
    _style(s.ws, s.col)

    # ── SQL Setup (one line per row so long scripts fit) ──
    ss = wb.create_sheet("SQL Setup")
    ss["A1"] = "Copy all of column A (A3 down) into a new SSMS query window on the bonus database and run it once. " \
               "Then run any value's 'SQL to check it yourself' (row 6 of the other sheets) in the same window."
    ss["A1"].font = Font(name=FONT, size=10, bold=True)
    ss["A1"].alignment = Alignment(wrap_text=True)
    ss.row_dimensions[1].height = 30
    for i, line in enumerate(setup.splitlines(), start=3):
        cell = ss.cell(i, 1, line)
        cell.font = Font(name="Consolas", size=9)
    ss.column_dimensions["A"].width = 160

    # ── Labour Analysis (Crew Labour) ──
    s = Sheet(wb, "Labour Analysis")
    cl = queries.crew_labour(f)
    pp, cc = cl["people"], cl["crews"]
    w = [f"PERIOD IN ({_q(periods)})", f"GANGTYPE IN ({_q(types)})"] + ([f"SECTION IN ({_q(sections)})"] if sections else [])
    W = " AND ".join(w)
    grp = "GROUP BY PERIOD, SECTION, GANG, GANGTYPE, WAGECODE"
    tot = lambda k: sum(r[k] or 0 for r in pp)  # noqa: E731
    avail = sum((r["employees"] or 0) * (r["ms"] or 0) for r in pp)
    src = "PARTICIPANTSEARN<month> + GANGLINKEARN<month> (crew) → #crewlab (SQL Setup step 7)"
    lab_note = ("From the bonus calculation's participant rows: officials left out, only each person's row in a stope team gang "
                "(breaking, cleaning, centre gully, monowinch, equipping) that belongs to a crew. ")
    gw = [f"PERIOD IN ({_q(periods)})", f"GANGTYPE IN ({_q(types)})", "CREW IS NOT NULL"] + ([f"SECTION IN ({_q(sections)})"] if sections else [])
    GW = " AND ".join(gw)
    gsrc = "GANGLINKEARN<month> → #crewgang (SQL Setup step 9)"
    gnote = ("Labour as the bonus system counts it: each gang's shifts ÷ the shifts in the month, rounded "
             f"(GANGSHIFTS ÷ MONTHSHIFTS), added over the crews and months, ÷ {n} months.")
    for label, key, t in (("Avg labour breaking (per month, all crews)", "lab_b", "STOPE BREAKING"),
                          ("Avg labour cleaning (per month, all crews)", "lab_c", "STOPE CLEANING"),
                          ("Total avg labour (per month, all crews)", "lab_t", None)):
        q = f"SELECT ROUND(SUM(LABOUR) / {n}.0, 4) AS value FROM #crewgang WHERE {GW}" + (f" AND GANGTYPE = '{t}';" if t else ";")
        s.add(label, round(sum(c[key] for c in cc) / n, 4), gsrc, "GANG, SECTION, GANGTYPE, CREW, GANGSHIFTS, MONTHSHIFTS",
              gnote + ("" if t else " All stope team gang types of the crews."), q, run(q), "#,##0.0")
    q = f"SELECT COUNT(*) AS value FROM (SELECT DISTINCT PERIOD, SECTION, CREW, EMPLOYEE_NO FROM #crewlab WHERE {W}) x;"
    s.add("People (person-crew-months)", sum(c["people"] for c in cc), src, "EMPLOYEE_NO, CREW",
          lab_note + "Each person counted once per crew per month.", q, run(q), "#,##0")
    reps = {}
    for c in cc:
        reps.setdefault((c["section"], c["crew"]), set()).update(c["reps"])
    q = f"SELECT COUNT(*) AS value FROM (SELECT DISTINCT SECTION, CREW, EMPLOYEE_NO FROM #crewlab WHERE {W} AND EMPLOYEESAFETYREPIND > 0) x;"
    s.add("Safety reps (different people per crew)", sum(len(v) for v in reps.values()), src, "EMPLOYEESAFETYREPIND, EMPLOYEE_NO, CREW",
          lab_note + "Appointed safety representatives (EMPLOYEESAFETYREPIND not 0), each person counted once per crew over the "
          "chosen months, added over the crews.", q, run(q), "#,##0")
    for label, k, col, why in (
            ("Total shifts worked", "shifts", "SHIFTS_WORKED", "Shifts worked by the crew members (the bonus is pro-rated on these)."),
            ("Shifts lost due to AWOP", "awop_shifts", "AWOP_SHIFTS", "Shifts absent without permission."),
            ("Safety bonus paid (participants)", "safety", "EMPLOYEESAFETYBONUS", "Safety bonus; equals payroll code 71 (calc engine)."),
    ):
        q = f"SELECT ROUND(SUM({col}), 2) AS value FROM #crewlab WHERE {W};"
        s.add(label, tot(k), src, col, lab_note + why, q, run(q), "#,##0" if k in ("shifts", "awop_shifts") else "#,##0.00")
    q = f"SELECT ROUND(SUM(EMPLOYEESTOPETEAMBONUS + EMPLOYEEEEQUIPPINGBONUS + EMPLOYEEDRILLERFINALBONUS), 2) AS value FROM #crewlab WHERE {W};"
    s.add("Production bonus paid (participants)", tot("prod"), src, "EMPLOYEESTOPETEAMBONUS, EMPLOYEEEEQUIPPINGBONUS, EMPLOYEEDRILLERFINALBONUS",
          lab_note + "Stope team (KA) + equipping (RX) + driller (BF) bonus from the calculation.", q, run(q))
    q = f"SELECT ROUND(SUM(EMPLOYEEAWOPPENALTY + EMPLOYEESAFETYAWOPPENALTY), 2) AS value FROM #crewlab WHERE {W};"
    s.add("AWOP penalties", tot("awop_pen") + tot("awop_pen_safety"), src, "EMPLOYEEAWOPPENALTY, EMPLOYEESAFETYAWOPPENALTY",
          lab_note + "Bonus deducted for AWOP, production and safety parts.", q, run(q))
    q = (f"SELECT SUM(n * ms) FROM (SELECT COUNT(DISTINCT EMPLOYEE_NO) AS n, MAX(MONTHSHIFTS) AS ms FROM #crewlab WHERE {W} {grp}) g;")
    s.add("Shifts available (employees × measuring shifts)", avail, src, "EMPLOYEE_NO, MONTHSHIFTS",
          lab_note + "For each gang and wage code: employees × the month's measuring shifts, added up. Used for Attendance % and "
          "Other Shifts Lost.", q, run(q), "#,##0")
    sick_w = " AND ".join("c." + x for x in w)
    sick_sum = (f"SELECT SUM(s.SICK) FROM #sick s WHERE EXISTS (SELECT 1 FROM #crewlab c WHERE c.PERIOD = s.PERIOD "
                f"AND c.SECTION = s.SECTION AND c.GANG = s.GANG AND c.EMPLOYEE_NO = s.EMPLOYEE_NO AND {sick_w})")
    q = sick_sum.replace("SELECT SUM(s.SICK)", "SELECT SUM(s.SICK) AS value", 1) + ";"
    s.add("Shifts lost due to sick leave", tot("sick"), "BONUSSHIFTS (attendance register) → #sick (SQL Setup step 10)",
          "DAY0..DAY44 (day codes), EMPLOYEE_NO, GANG, SECTION",
          lab_note + "Days with a sick code in the attendance register for the same people (own-section row only). Sick codes "
          "(case-sensitive, Harmony legend): C, S, c, s, f, F, m, M, p, 2, 7.", q, run(q), "#,##0")
    q = (f"SELECT (SELECT SUM(n * ms) FROM (SELECT COUNT(DISTINCT EMPLOYEE_NO) AS n, MAX(MONTHSHIFTS) AS ms FROM #crewlab WHERE {W} {grp}) g)"
         f" - (SELECT SUM(SHIFTS_WORKED + AWOP_SHIFTS) FROM #crewlab WHERE {W}) - ({sick_sum}) AS value;")
    s.add("Other shifts lost", avail - tot("shifts") - tot("awop_shifts") - tot("sick"), src,
          "MONTHSHIFTS, SHIFTS_WORKED, AWOP_SHIFTS, sick days",
          lab_note + "Shifts available − shifts worked − AWOP shifts − sick shifts (leave, training, off days and other absences).",
          q, run(q), "#,##0")
    q = (f"SELECT (SELECT SUM(SHIFTS_WORKED) FROM #crewlab WHERE {W}) / NULLIF((SELECT SUM(n * ms) FROM (SELECT COUNT(DISTINCT EMPLOYEE_NO) AS n, "
         f"MAX(MONTHSHIFTS) AS ms FROM #crewlab WHERE {W} {grp}) g), 0);")
    s.add("Attendance %", tot("shifts") / avail if avail else 0, src, "SHIFTS_WORKED, MONTHSHIFTS",
          lab_note + "Shifts worked ÷ shifts available.", q, run(q), "0.0%")
    lw = [f"PERIOD IN ({_q(periods)})", f"GANGTYPE IN ({_q(types)})", "CREW IS NOT NULL", "IND > 0"] + ([f"SECTION IN ({_q(sections)})"] if sections else [])
    q = f"SELECT COUNT(*) FROM #lti WHERE {' AND '.join(lw)};"
    s.add("Safety incidents (gang-months with a lost-time injury)", sum(c["lti"] for c in cc), "GANGLINKEARN<month> → #lti (SQL Setup step 8)",
          "GANGLTI", "Months in which a crew's stope team gang had a lost-time injury (GANGLTI = 'L1').",
          q, run(q), "0")
    _style(s.ws, s.col)

    # ── Read Me ──
    lines = [
        ("Joel Stoping Analysis — Audit Pack", True),
        (f"Generated {datetime.now():%Y-%m-%d %H:%M} from database {settings.DB_NAME} on {settings.DB_SERVER}.", False),
        (f"Filters: {filt}.", False),
        ("Policy: JC_202505_STOPE_REV02 (with the Notes for the Record of 18 March 2025 and 29 April 2025). Scope: stope team "
         "crews only (stope breaking, stope cleaning, centre gully, monowinch, equipping).", False),
        ("", False),
        ("What this is", True),
        ("Every value the dashboard shows for these filters, with where it comes from and how it was worked out, so it can be "
         "tested independently. Each value is one column. The rows are:", False),
    ] + [(f"   Row {i}: {label}" + {
        2: " — the number on the dashboard (yellow). Some are Excel formulas built from other columns; hover for the formula.",
        6: " — a query you can run yourself in SQL Server Management Studio.",
        7: " — the result of that query when this pack was made.",
        8: " — YES when row 2 and row 7 agree to within R0.01 (or 0.01 m²)."}.get(i, ""), False)
        for i, label in enumerate(ROW_LABELS, start=1)] + [
        ("", False),
        ("How to test", True),
        ("1. Open SQL Server Management Studio, connect to the bonus database and open a new query window.", False),
        ("2. Copy column A of the 'SQL Setup' sheet (from A3 down), paste it and run it. It builds temporary tables "
         "(#gt, #raw, #pay, #m2, #links, #gangs, #participants, #crewlab, #lti, #crewgang, #sick) that only exist in that window.", False),
        ("3. Copy any value's row-6 query, run it in the same window and compare with row 2.", False),
        ("4. To test the rules themselves, read the comments in the SQL Setup script: each rule (recoveries, corrections on gang "
         "'Dummy', gang-type look-up, duplicate survey rows, survey m² before the stoping-width factor) is written out there.", False),
        ("", False),
        ("Sheets", True),
        ("Headline Values — the KPI cards and the % changes. By Section — m² and bonus per section. By Gang Type — bonus per "
         "gang type. By Month — m² and bonus per month. Labour Analysis — the Crew Labour figures (labour, shifts, "
         "attendance, labour bonus, incidents). SQL Setup — the script to run first.", False),
        ("", False),
        ("Notes", True),
        ("• Bonus figures are what payroll actually paid (PAYROLL table), not the bonus calculation tables.", False),
        ("• m² is measured per workplace and cannot be split by gang type, so m² ignores the gang-type filter.", False),
        ("• Joel has no planned (call) m²: the scheme pays on m² per person, so Planned m² and Achievement are n/a.", False),
        ("• The SQL and the program follow the same rules but are written separately; row 8 shows they agree.", False),
    ]
    for i, (txt, bold) in enumerate(lines, start=1):
        cell = readme.cell(i, 1, txt)
        cell.font = Font(name=FONT, size=12 if i == 1 else 10, bold=bold, color=NAVY if bold else "000000")
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    readme.column_dimensions["A"].width = 140

    wb.calculation.fullCalcOnLoad = True
    conn.close()
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
