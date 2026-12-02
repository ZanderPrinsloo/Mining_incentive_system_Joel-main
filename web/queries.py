"""All SQL lives here. Each function returns plain dicts/lists for the Flask routes.

Joel mine, database STPTM13000, policy JC_202505_STOPE_REV02 (see docs/policy_JC_REV02.md).
Verified data rules (see docs/data_model.md; re-check with scripts/verify_*.py):
- Every rand figure comes from PAYROLL. A period's earned bonus = gross sends + same-period
  corrections; RECOVERY rows withhold an *earlier* period's overpayment and are reported apart.
- Stope team money = codes KA (stope team), BF (driller) and RX (equipping) as production, 71 / 71C as safety,
  from the participants' calculation (PAYROLL.TABLENAME = PARTICIPANTSEARN). Everything from the miners'
  calculation (TABLENAME = MINERSEARN: DR, 71B and the stores / equipper miners' KA and RX) is "miners".
- Actual m²: PRODUCTIONEARN<P> repeats some workplaces -> MAX per workplace of the survey m² before the
  stoping-width factor (WORKPLACETOTALSTOPESQM + WORKPLACETOTALLEDGESQM + WORKPLACEEXTRAM2).
- Joel has no planned (call) m²: the scheme pays on m² per person (Appendix I), so planned m² is n/a.
- PARTICIPANTSEARN<P>/MINERSEARN<P> are calc-engine snapshots (an estimate of payroll); used for the
  bonus component split, outcomes, labour, safety and the simulator.
"""
import hashlib
import math
import os
import pickle
import re
import statistics
import threading
from concurrent.futures import ThreadPoolExecutor
import time
from collections import Counter, defaultdict
from pathlib import Path

from sqlalchemy import create_engine, text

from config import settings

_engine = None

# PAYROLL earnings code -> (participant group, component). TABLENAME decides miners vs stope team.
CODES = {
    "KA": ("team", "production"),     # stope team bonus
    "BF": ("team", "production"),     # driller bonus (paid to the crews' drillers)
    "RX": ("team", "production"),     # equipping bonus (equipping crews)
    "71": ("team", "safety"),
    "71C": ("team", "safety"),
    "DR": ("miner", "production"),
    "71A": ("miner", "safety"),
    "71B": ("miner", "safety"),
}
MINERS = "MINERS"
# Gang types this program analyses (config.yaml scope.gang_types); everything else is excluded.
SCOPE = set(settings.SCOPE_GANG_TYPES)
UNMAPPED = "UNMAPPED"
BREAKING = "STOPE BREAKING"
SAVG = "S_AVG"                # payroll section of the section-average equipping crews (no m² of their own)
PARTIAL_THRESHOLD = 0.9       # payroll earned / calc below this -> period still being paid
LATEST_TTL = 600              # seconds; the newest periods are still receiving payroll sends


def get_engine():
    global _engine
    if _engine is None:
        if not settings.db_configured():
            raise RuntimeError("Database not configured: set DB_SERVER and DB_NAME in .env")
        _engine = create_engine(settings.sqlalchemy_url(), pool_pre_ping=True, future=True)
    return _engine


def rows(sql, **params):
    with get_engine().connect() as conn:
        result = conn.execute(text(sql), params)
        return [dict(r._mapping) for r in result]


def health():
    if not settings.db_configured():
        return {"ok": False, "server": settings.DB_SERVER, "database": None,
                "error": "DB_NAME not set"}
    try:
        info = rows("SELECT @@SERVERNAME AS server_name, DB_NAME() AS database_name")[0]
        return {"ok": True, **info}
    except Exception as exc:  # surfaced on the page, not swallowed
        return {"ok": False, "server": settings.DB_SERVER, "database": settings.DB_NAME,
                "error": str(exc)}


# ---------------------------------------------------------------- periods & cache

_cache = {}
_cache_lock = threading.Lock()


def _cached(key, fn, ttl=None):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and (ttl is None or now - hit[0] < ttl):
            return hit[1]
    value = fn()
    with _cache_lock:
        _cache[key] = (now, value)
    return value


def clear_cache():
    """Forget everything, in memory and on disk (the "Reload data" button)."""
    global _fp_value
    with _cache_lock:
        _cache.clear()
        for c in (_labour_cache, _crew_lab_cache, _safety_cache):
            c.clear()
        for g in (_labour_period, _crew_labour_period, _safety_period):
            g.clear()
        _mem_facts.clear()
        _fp_value = None
    for f in CACHE_DIR.glob("*.pkl"):
        try:
            f.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- disk cache of period facts
#
# Each period's facts are kept in data/cache/facts_<period>.pkl and reloaded from SQL only when its
# fingerprint changes:
#   - the month-loading code (_load_period and its helpers; other code changes keep the cache)
#   - PAYROLL for the period: row count, total, latest send date (new sends / corrections)
#   - row counts of the period's snapshot tables (re-imports / recalculations)
#   - row count of GANGLINK for the period (gang-type history)

CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "cache"
_SRC = Path(__file__).read_text(encoding="utf-8")
CODE_VERSION = hashlib.sha1(_SRC[_SRC.index("def _load_period(p):"):_SRC.index("def period_facts(p):")]
                            .encode()).hexdigest()[:12]
FINGERPRINT_TTL = 60          # seconds between fingerprint checks (one quick query)
_mem_facts = {}               # period -> (fingerprint, facts)


def _fingerprints():
    def load():
        fp = defaultdict(list)
        for r in rows("""
            SELECT RTRIM(PERIOD) AS p, COUNT(*) AS n,
                   ROUND(SUM(TRY_CAST(EARNINGSVALUE AS float)), 2) AS total,
                   MAX(RTRIM(SENDDATE)) AS last_send
            FROM PAYROLL GROUP BY PERIOD"""):
            fp[r["p"]].append(("payroll", r["n"], r["total"], r["last_send"]))
        for r in rows("""
            SELECT t.name AS name, SUM(pt.rows) AS n
            FROM sys.tables t JOIN sys.partitions pt ON pt.object_id = t.object_id AND pt.index_id IN (0, 1)
            WHERE t.name LIKE '%EARN[0-9][0-9][0-9][0-9][0-9][0-9]'
            GROUP BY t.name"""):
            fp[r["name"][-6:]].append((r["name"][:-6], r["n"]))
        for r in rows("SELECT RTRIM(PERIOD) AS p, COUNT(*) AS n FROM GANGLINK GROUP BY PERIOD"):
            fp[r["p"]].append(("GANGLINK", r["n"]))
        return {p: hashlib.sha1(repr((CODE_VERSION, sorted(v, key=repr))).encode()).hexdigest()
                for p, v in fp.items()}

    # Only the very first call waits for the query (~1 s). After that requests get the last
    # result straight away, and a stale result is refreshed in the background, one at a time.
    global _fp_value, _fp_time, _fp_refreshing
    if _fp_value is None:
        with _fp_lock:
            if _fp_value is None:
                _fp_value, _fp_time = load(), time.time()
        return _fp_value
    if time.time() - _fp_time > FINGERPRINT_TTL and not _fp_refreshing:
        with _fp_lock:
            if not _fp_refreshing:
                _fp_refreshing = True

                def refresh():
                    global _fp_value, _fp_time, _fp_refreshing
                    try:
                        _fp_value, _fp_time = load(), time.time()
                    except Exception:
                        _fp_time = time.time()        # try again after the next TTL
                    finally:
                        _fp_refreshing = False
                threading.Thread(target=refresh, daemon=True).start()
    return _fp_value


_fp_value, _fp_time, _fp_refreshing = None, 0.0, False
_fp_lock = threading.Lock()


def _disk_load(p, fp, kind="facts"):
    f = CACHE_DIR / f"{kind}_{p}.pkl"
    try:
        with open(f, "rb") as fh:
            stored = pickle.load(fh)
        if stored.get("fingerprint") == fp:
            return stored["facts"]
    except FileNotFoundError:
        pass
    except Exception:   # damaged file (e.g. two programs wrote it at once): drop it, it is rebuilt from SQL
        try:
            f.unlink()
        except OSError:
            pass
    return None


def _disk_save(p, fp, facts, kind="facts"):
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        # A temp name per process/thread, so two copies of the program can't write into the same file.
        tmp = CACHE_DIR / f"{kind}_{p}.pkl.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "wb") as fh:
            pickle.dump({"fingerprint": fp, "facts": facts}, fh, protocol=pickle.HIGHEST_PROTOCOL)
        tmp.replace(CACHE_DIR / f"{kind}_{p}.pkl")
    except OSError:
        pass   # the cache is an optimisation only


def _period_ok(p):
    if not re.fullmatch(r"\d{6}", p or ""):
        raise ValueError(f"bad period {p!r}")
    return p


def periods():
    """Periods with a full set of snapshot tables and at least one payroll row, ascending."""
    def load():
        tables = {r["name"] for r in rows(
            "SELECT name FROM sys.tables WHERE name LIKE '%EARN[0-9][0-9][0-9][0-9][0-9][0-9]'")}
        paid = {r["p"] for r in rows("SELECT DISTINCT RTRIM(PERIOD) AS p FROM PAYROLL")}
        need = ("PARTICIPANTSEARN", "MINERSEARN", "PRODUCTIONEARN", "GANGLINKEARN")
        return sorted(p for p in paid if re.fullmatch(r"\d{6}", p)
                      and all(f"{t}{p}" in tables for t in need))
    return _cached("periods", load, ttl=LATEST_TTL)


def _ttl_for(p):
    recent = periods()[-2:]
    return LATEST_TTL if p in recent else None


# ---------------------------------------------------------------- per-period facts

def _load_period(p):
    _period_ok(p)
    prod, link = f"PRODUCTIONEARN{p}", f"GANGLINKEARN{p}"
    part, mine = f"PARTICIPANTSEARN{p}", f"MINERSEARN{p}"

    # Gang -> gang type: the month's gang-link snapshot, then the participants' own gang type, then the
    # GANGLINK history for the month, then the nearest month in GANGLINK.
    gang_map = {}
    for r in rows(f"""
        SELECT UPPER(RTRIM(GANG)) AS gang, MAX(RTRIM(GANGTYPE)) AS gang_type
        FROM {part} WHERE RTRIM(GANGTYPE) NOT IN ('', '0') GROUP BY GANG"""):
        gang_map[r["gang"]] = r["gang_type"]
    for r in rows(f"""
        SELECT UPPER(RTRIM(GANG)) AS gang, MAX(RTRIM(GANGTYPE)) AS gang_type
        FROM {link} GROUP BY GANG"""):
        gang_map[r["gang"]] = r["gang_type"]
    history = _gang_type_history()

    def gang_type_of(gang):
        g = (gang or "").upper()
        return (gang_map.get(g) or history["by_period"].get((p, g)) or _nearest_type(history, g, p)
                or UNMAPPED)

    # Employee-level payroll rows, aggregated after resolving gangs. TABLENAME says which bonus
    # calculation produced the payment (MINERSEARN = miners, PARTICIPANTSEARN = gang participants).
    raw = rows("""
        SELECT RTRIM(SECTION) AS section, RTRIM(GANG) AS gang, RTRIM(EARNINGSCODE) AS code,
               RTRIM(EMPLOYEE_NO) AS emp, RTRIM(EARNINGSSIGN) AS sign, RTRIM(TABLENAME) AS tbl,
               SUM(TRY_CAST(EARNINGSVALUE AS float)) AS value
        FROM PAYROLL WHERE RTRIM(PERIOD) = :p
        GROUP BY SECTION, GANG, EARNINGSCODE, EMPLOYEE_NO, EARNINGSSIGN, TABLENAME""", p=p)

    # Corrections are booked on gang 'Dummy' under the section of the payment they reverse. Keep that
    # section and take the gang from the employee's gross send: same section + code first, then looser.
    home = {}
    for r in sorted(raw, key=lambda r: -(r["value"] or 0)):
        if r["sign"] == "+" and r["gang"] != "Dummy" and not r["gang"].startswith("RECOVERY"):
            for key in ((r["emp"], r["section"], r["code"]), (r["emp"], r["section"], None),
                        (r["emp"], None, r["code"]), (r["emp"], None, None)):
                home.setdefault(key, r["gang"])

    # Recoveries are booked on gang 'RECOVERY<ref>'; attribute them to the employee's gang in
    # this period, else their most recent earlier gang, so they can be scoped like any other row.
    last_gang = _employee_last_gang()

    agg = defaultdict(lambda: {"value": 0.0, "emps": set()})
    gang_emps = defaultdict(set)
    emp_paid = defaultdict(lambda: {"production": 0.0, "safety": 0.0, "driller": 0.0, "section": None})
    for r in raw:
        group, component = CODES.get(r["code"], ("other", "other"))
        if r["tbl"] == "MINERSEARN":
            group = "miner"
        elif r["tbl"] == "PARTICIPANTSEARN" and group == "miner":
            group = "team"
        section, gang = r["section"], r["gang"]
        kind = ("recovery" if gang.startswith("RECOVERY")
                else "gross" if r["sign"] == "+" else "correction")
        if group == "miner":
            gang_type = MINERS
        else:
            if gang == "Dummy" or kind == "recovery":
                gang = next((home[k] for k in ((r["emp"], section, r["code"]),
                                               (r["emp"], section, None),
                                               (r["emp"], None, r["code"]),
                                               (r["emp"], None, None)) if k in home),
                            _last_gang_before(last_gang, r["emp"], p) or gang)
            gang = gang.upper()
            gang_type = gang_type_of(gang)
        if kind == "gross":
            gang_emps[(section, gang)].add(r["emp"])
        a = agg[(section, gang, r["code"], kind, group, component, gang_type)]
        a["value"] += r["value"] or 0.0
        a["emps"].add(r["emp"])
        if kind != "recovery" and group == "team" and component in ("production", "safety"):
            ep = emp_paid[(r["emp"], gang)]
            ep[component] += r["value"] or 0.0
            if r["code"] == "BF":
                ep["driller"] += r["value"] or 0.0
            ep["section"] = ep["section"] or section

    payroll = [{"section": k[0], "gang": k[1], "code": k[2], "kind": k[3], "group": k[4],
                "component": k[5], "gang_type": k[6], "value": v["value"],
                "employees": len(v["emps"])} for k, v in agg.items()]
    employees = [{"section": k[0], "gang": k[1], "n": len(v)} for k, v in gang_emps.items()]

    # Actual (survey) m² per workplace, before the stoping-width factor. The bonus system's own pre-factor
    # totals exist from 202108; older snapshots only have WORKPLACETOTALSQM (no factors were applied then).
    if "WORKPLACETOTALSTOPESQM" in _cols(prod):
        m2_expr = (f"MAX({_num0(prod, 'WORKPLACETOTALSTOPESQM')}) + MAX({_num0(prod, 'WORKPLACETOTALLEDGESQM')})"
                   f" + MAX({_num0(prod, 'WORKPLACEEXTRAM2')})")
        stope_expr, ledge_expr = (f"MAX({_num0(prod, 'WORKPLACETOTALSTOPESQM')})",
                                  f"MAX({_num0(prod, 'WORKPLACETOTALLEDGESQM')})")
    else:
        m2_expr = f"MAX({_num0(prod, 'WORKPLACETOTALSQM')})"
        stope_expr, ledge_expr = f"MAX({_num0(prod, 'STOPESQM')})", f"MAX({_num0(prod, 'LEDGESQM')})"
    workplaces = rows(f"""
        SELECT RTRIM(SECTION) AS section, RTRIM(WORKPLACE) AS workplace,
               MAX({_txt(prod, 'DESCRIPTION')}) AS name,
               {m2_expr} AS m2,
               {m2_expr} AS pre_m2,
               MAX({_num(prod, 'WORKPLACETOTALSQM')}) AS bonus_m2,
               {stope_expr} AS stope_m2, {ledge_expr} AS ledge_m2,
               MAX({_num0(prod, 'WORKPLACEEXTRAM2')}) AS extra_m2,
               MAX({_num(prod, 'WORKPLACESTOPEWIDTH')}) AS width_var,
               MAX({_num(prod, 'CHANNELWIDTH')}) AS channel_width,
               MAX({_num(prod, 'WORKPLACEPHYSICALCONDITIONRATE')}) AS phys
        FROM {prod} GROUP BY SECTION, WORKPLACE""")
    wp_m2 = defaultdict(float)
    for w in workplaces:
        wp_m2[w["workplace"]] += w["m2"] or 0

    # Gang-link gangs. Joel credits m² to the crew (breaking, cleaning, centre gully, monowinch and equipping
    # gangs of one crew share it); the gang's m² here is the survey m² of the workplaces it is linked to.
    crew_rows = rows(f"""
        SELECT UPPER(RTRIM(GANG)) AS gang, RTRIM(CREW) AS crew, COUNT(*) AS n
        FROM {link} GROUP BY GANG, CREW""") if "CREW" in _cols(link) else []
    crew_of = {}
    for r in sorted(crew_rows, key=lambda r: (-(r["n"] or 0), r["crew"] or "")):
        if r["crew"] and r["crew"] not in ("0", ""):
            crew_of.setdefault(r["gang"], r["crew"])
    gangs = rows(f"""
        SELECT UPPER(RTRIM(GANG)) AS gang, MAX(RTRIM(SECTION)) AS section,
               MAX(RTRIM(GANGTYPE)) AS gang_type, COUNT(DISTINCT RTRIM(WORKPLACE)) AS n_workplaces,
               MAX({_num(link, 'CREWTOTALSQM')}) AS bonus_m2,
               MAX({_num(link, 'CREWLABOUR')}) AS sys_labour,
               MAX({_num(link, 'CREWEFFICIENCY')}) AS efficiency,
               MAX({_num(link, 'CREWPHYSICALCONDITIONRATE')}) AS phys_rate,
               MAX({_txt(link, 'CREWRATETYPE')}) AS rate_type,
               MAX({_num(link, 'CREWFULLSTOPINGBONUS')}) AS crew_full,
               MAX({_num(link, 'CREWSTOPINGBONUS')}) AS crew_stoping,
               MAX({_num(link, 'CREWSWEEPINGSPENALTYPERCENTAGE')}) AS sweep_pct,
               MAX({_num(link, 'CREWMMPENALTYPERCENTAGE')}) AS mm_pct,
               MIN({_num(link, 'CREWSAFETYPENALTYPERCENTAGE')}) AS safety_pct,
               MAX({_txt(link, 'GANGLTI')}) AS lti_code,
               MAX({_txt(link, 'CREWLTI')}) AS crew_lti_code,
               MAX({_txt(link, 'GANGLTIPENALTYDESCRIPTION')}) AS lti_descr
        FROM {link} GROUP BY GANG""")
    has_crew_cols = "CREWSAFETYPENALTYPERCENTAGE" in _cols(link)

    gang_workplaces = rows(f"""
        SELECT UPPER(RTRIM(GANG)) AS gang, RTRIM(WORKPLACE) AS workplace,
               MAX({_txt(link, 'WORKPLACE_NAME')}) AS name,
               MAX({_num(link, 'WORKPLACEPHYSICALCONDITIONRATE')}) AS phys,
               MAX({_num(link, 'WORKPLACESTOPEWIDTHRATE')}) AS sw_pen,
               MAX({_num(link, 'WORKPLACECHANNELWIDTHRATE')}) AS cw,
               MAX({_num(link, 'WORKPLACELEDGERATE')}) AS ledge,
               MAX({_num(link, 'WORKPLACESTEEPSTOPERATE')}) AS steep,
               MAX({_num(link, 'WORKPLACEWINZERATE')}) AS winze,
               MAX({_num(link, 'WORKPLACEDIFFICULTWINZERATE')}) AS dwinze,
               MAX({_num(link, 'WORKPLACEDOUBLECUTRATE')}) AS dcut,
               MAX({_num(link, 'WORKPLACERGMFACTOR')}) AS rgm,
               MAX({_num(link, 'WORKPLACEPILLARPENALTYPERCENTAGE')}) AS pillar
        FROM {link} GROUP BY GANG, WORKPLACE""")
    wp_sw = {}
    for r in rows(f"SELECT RTRIM(WORKPLACE) AS wp, MAX({_num(prod, 'WORKPLACESWRATE')}) AS swf FROM {prod} GROUP BY WORKPLACE"):
        wp_sw[r["wp"]] = r["swf"]
    g_m2 = defaultdict(float)
    for w in gang_workplaces:
        w["m2"] = wp_m2.get(w["workplace"], 0.0)
        w["call_m2"] = None
        w["sw_factor"] = wp_sw.get(w["workplace"])
        g_m2[w["gang"]] += w["m2"]
    for g in gangs:
        g["crew"] = crew_of.get(g["gang"])
        # Section-average equipping gangs (S_AVG) service many crews' panels but have no m² of their own.
        g["m2"] = 0.0 if g["section"] == SAVG else g_m2.get(g["gang"], 0.0)
        g["call_m2"] = None         # Joel has no production call (planned m²)
        g["kpf"] = None
        g["exc"] = None
        g["factor"] = (g["crew_stoping"] / g["crew_full"]) if g["crew_full"] and g["crew_stoping"] else 1.0

    # Per-person calc records (participants' home rows: a real gang type, something earned or deducted).
    pc = _cols(part)

    def pn(c):
        return _num0(part, c)
    people = rows(f"""
        SELECT RTRIM(EMPLOYEE_NO) AS emp, RTRIM(SECTION) AS section, UPPER(RTRIM(GANG)) AS gang,
               UPPER(RTRIM(GANGTYPE)) AS gang_type, {_txt(part, 'WAGECODE')} AS wagecode,
               {pn('EMPLOYEESTOPINGBONUS')} AS stoping_net, {pn('EMPLOYEESWEEPINGPENALTY')} AS sweepings,
               {pn('EMPLOYEEMMPENALTY')} AS midmonth, {pn('EMPLOYEEDRILLERFINALBONUS')} AS driller,
               {pn('EMPLOYEEPRODUCTIONBONUS')} AS prodbonus, {pn('EQUIPPINGPRODUCTIONBONUS')} AS eq_prod,
               {pn('EMPLOYEEAWOPPENALTY')} AS awop_emp, {pn('EQUIPPINGAWOPPENALTY')} AS awop_eq,
               {pn('EMPLOYEEPENALTY')} AS pen_emp, {pn('EQUIPPINGPENALTY')} AS pen_eq,
               {pn('EMPLOYEEAWOPPERCENTAGE')} AS awop_pct,
               {pn('EMPLOYEEPRESAFETYBONUS')} AS presafety, {pn('EQUIPPINGPRESAFETYBONUS')} AS eq_presafety,
               {pn('EMPLOYEESAFETYAWOPPENALTY')} AS awop_safety_emp, {pn('EQUIPPINGSAFETYAWOPPENALTY')} AS awop_safety_eq,
               {pn('EMPLOYEESAFETYBONUS')} AS safety, {pn('EMPLOYEESTOPETEAMBONUS')} AS ka,
               {pn('EMPLOYEEEEQUIPPINGBONUS')} AS rx,
               {_num(part, 'EMPLOYEESAFETYREPRATE')} AS rep, {_num(part, 'EMPLOYEESUPERVISIONRATE')} AS supervision,
               {_num(part, 'EMPLOYEEPARTICIPATIONRATE')} AS share, {_num(part, 'EMPLOYEEFACTOR')} AS emp_factor,
               {pn('SHIFTS_WORKED')} AS shifts, {_num(part, 'MONTHSHIFTS')} AS ms
        FROM {part}
        WHERE RTRIM(GANGTYPE) NOT IN ('', '0')
          AND ({pn('EMPLOYEESTOPINGBONUS')} <> 0 OR {pn('EMPLOYEESTOPETEAMBONUS')} <> 0
               OR {pn('EMPLOYEEEEQUIPPINGBONUS')} <> 0 OR {pn('EMPLOYEEDRILLERFINALBONUS')} <> 0
               OR {pn('EMPLOYEESAFETYBONUS')} <> 0 OR {pn('EQUIPPINGPRODUCTIONBONUS')} <> 0)""") \
        if {"EMPLOYEESTOPINGBONUS", "EMPLOYEESTOPETEAMBONUS"} <= pc else []
    for x in people:
        savg = x["section"] == SAVG
        x["savg"] = savg
        x["awop"] = x["awop_eq"] if savg else x["awop_emp"]
        x["penalty"] = x["pen_eq"] if savg else x["pen_emp"]
        x["awop_safety"] = x["awop_safety_eq"] if savg else x["awop_safety_emp"]
        x["production"] = x["ka"] + x["rx"] + x["driller"]
        # Stoping (base): the production bonus before the sweepings / ORM-visit penalties, AWOP and other
        # penalties, without the driller bonus (so the parts add up to KA + RX + BF exactly).
        x["stoping"] = (x["production"] - x["sweepings"] - x["midmonth"] - x["driller"]
                        - x["awop"] - x["penalty"])
        x["safety_base"] = x["eq_presafety"] if savg else x["presafety"]

    # Calc-engine split per section and gang (the parts add up to production = KA + RX + BF).
    comp = defaultdict(lambda: dict.fromkeys(CALC_KEYS, 0.0))
    for x in people:
        c = comp[(x["section"], x["gang"])]
        for k in ("stoping", "sweepings", "midmonth", "driller", "awop", "penalty", "production", "safety"):
            c[k] += x[k]
    comp_team = [{"section": k[0], "gang": k[1], **v} for k, v in comp.items()]

    calc_total = rows(f"""
        SELECT (SELECT SUM({pn('EMPLOYEESTOPETEAMBONUS')} + {pn('EMPLOYEEEEQUIPPINGBONUS')}
                           + {pn('EMPLOYEEDRILLERFINALBONUS')} + {pn('EMPLOYEESAFETYBONUS')}) FROM {part})
             + (SELECT SUM({_num0(mine, 'CONTRACTORBONUS')} + {_num0(mine, 'EMPLOYEESAFETYBONUS')}
                           + {_num0(mine, 'STORESBONUS')} + {_num0(mine, 'EQUIPPERBONUSTOPAY')}) FROM {mine}) AS total""")[0]["total"] or 0.0
    earned = sum(r["value"] for r in payroll if r["kind"] != "recovery")

    return {
        "period": p,
        "payroll": payroll,
        "employees": employees,
        "workplaces": workplaces,
        "gangs": gangs,
        "gang_workplaces": gang_workplaces,
        "has_crew_cols": has_crew_cols,
        "gang_types": {g: gang_type_of(g) for g in {r["gang"] for r in payroll} | set(gang_map)},
        "comp_team": comp_team,
        "people": people,
        "emp_paid": {f"{k[0]}|{k[1]}": v for k, v in emp_paid.items()},
        "comp_miner": [],
        "calc_total": calc_total,
        "partial": calc_total > 0 and earned / calc_total < PARTIAL_THRESHOLD,
        "paid_ratio": earned / calc_total if calc_total else None,
    }


def _employee_last_gang():
    """employee -> [(period, gang)] of gross sends, ascending, for attributing recoveries."""
    def load():
        out = defaultdict(list)
        for r in rows("""
            SELECT RTRIM(EMPLOYEE_NO) AS emp, RTRIM(PERIOD) AS p, MAX(RTRIM(GANG)) AS gang
            FROM PAYROLL
            WHERE RTRIM(EARNINGSSIGN) = '+' AND GANG NOT LIKE 'RECOVERY%'
              AND RTRIM(GANG) <> 'Dummy'
            GROUP BY EMPLOYEE_NO, PERIOD ORDER BY PERIOD"""):
            out[r["emp"]].append((r["p"], r["gang"]))
        return dict(out)
    return _cached("employee_last_gang", load, ttl=LATEST_TTL)


def _last_gang_before(history, emp, p):
    gang = None
    for period, g in history.get(emp, []):
        if period >= p:
            break
        gang = g
    return gang


def _month_idx(p):
    return int(p[:4]) * 12 + int(p[4:]) - 1


def _nearest_type(history, gang, p):
    """Gang's type in the nearest month that records it (ties go to the later month)."""
    known = history["by_gang"].get(gang)
    if not known:
        return None
    target = _month_idx(p)
    best = min(known, key=lambda q: (abs(_month_idx(q) - target), -_month_idx(q)))
    return known[best]


def _gang_type_history():
    def load():
        out = {"by_period": {}, "by_gang": defaultdict(dict)}
        for r in rows("""
            SELECT RTRIM(PERIOD) AS p, UPPER(RTRIM(GANG)) AS gang, MAX(RTRIM(GANGTYPE)) AS gang_type
            FROM GANGLINK GROUP BY PERIOD, GANG ORDER BY PERIOD"""):
            out["by_period"][(r["p"], r["gang"])] = r["gang_type"]
            out["by_gang"][r["gang"]][r["p"]] = r["gang_type"]
        return out
    return _cached("gang_type_history", load, ttl=LATEST_TTL)


def _cols(table):
    return _cached(("cols", table), lambda: {r["name"].upper() for r in rows(
        "SELECT name FROM sys.columns WHERE object_id = OBJECT_ID(:t)", t=table)})


def _num(table, col):
    return f"TRY_CAST({col} AS float)" if col in _cols(table) else "CAST(NULL AS float)"


def _num0(table, col):
    return f"ISNULL(TRY_CAST({col} AS float), 0)" if col in _cols(table) else "0"


def _txt(table, col):
    return f"RTRIM({col})" if col in _cols(table) else "CAST(NULL AS varchar(1))"


def _is_partial(p, ratio):
    """Still being paid: one of the two newest months with payroll below 90% of the calculation. Older months below 90%
    were recalculated after payment (never paid) and count as complete, unless payroll is clearly incomplete (< 50%)."""
    if ratio is None:
        return False
    return ratio < PARTIAL_THRESHOLD and (p in periods()[-2:] or ratio < 0.5)


def period_facts(p):
    fp = _fingerprints().get(p, "none")
    hit = _mem_facts.get(p)
    if hit and hit[0] == fp:
        facts = hit[1]
    else:
        facts = _disk_load(p, fp)
        if facts is None:
            facts = _load_period(p)
            _disk_save(p, fp, facts)
        _mem_facts[p] = (fp, facts)
    facts["partial"] = _is_partial(p, facts["paid_ratio"])
    return facts


# Calc-engine parts of the production bonus (Joel): they add up to KA + RX + BF on every record.
CALC_PARTS = ("stoping", "sweepings", "midmonth", "driller", "awop", "penalty", "safety")
CALC_KEYS = CALC_PARTS + ("production",)


# ---------------------------------------------------------------- filters

class Filters:
    def __init__(self, start=None, end=None, sections=None, gang_types=None):
        ps = periods()
        self.all_periods = ps
        self.end = end if end in ps else ps[-1]
        self.start = start if start in ps and start <= self.end else self.end
        self.periods = [p for p in ps if self.start <= p <= self.end]
        self.sections = set(sections or [])
        self.gang_types = set(gang_types or [])

    @classmethod
    def from_args(cls, args):
        def multi(name):
            vals = []
            for v in args.getlist(name):
                vals += [x for x in v.split(",") if x]
            return vals
        return cls(args.get("start"), args.get("end"), multi("section"), multi("gang_type"))

    def previous(self):
        """Same-length window immediately before this one (for period-over-period deltas)."""
        idx = self.all_periods.index(self.start)
        n = len(self.periods)
        if idx - n < 0:
            return None
        prev = self.all_periods[idx - n: idx]
        return Filters(prev[0], prev[-1], self.sections, self.gang_types)

    def sec_ok(self, s):
        return not self.sections or s in self.sections

    def type_ok(self, t):
        return t in SCOPE and (not self.gang_types or t in self.gang_types)


# ---------------------------------------------------------------- aggregation helpers

def _payroll_rows(f, p):
    """Payroll rows in scope (stope team crews) and matching the filters."""
    for r in period_facts(p)["payroll"]:
        if f.sec_ok(r["section"]) and f.type_ok(r["gang_type"]):
            yield r


def _period_summary(f, p):
    facts = period_facts(p)
    s = {"period": p, "partial": facts["partial"], "paid_ratio": facts["paid_ratio"],
         "production": 0.0, "safety": 0.0, "gross": 0.0, "corrections": 0.0, "recoveries": 0.0,
         "team": 0.0, "miner": 0.0, "excluded_miners": 0.0, "excluded_other": 0.0}
    # What the scope leaves out (earned, same section filter) -- shown as a note only.
    for r in facts["payroll"]:
        if r["kind"] != "recovery" and f.sec_ok(r["section"]) and r["gang_type"] not in SCOPE:
            s["excluded_miners" if r["gang_type"] == MINERS else "excluded_other"] += r["value"]
    for r in _payroll_rows(f, p):
        if r["kind"] == "recovery":
            s["recoveries"] += r["value"]
            continue
        s["gross" if r["kind"] == "gross" else "corrections"] += r["value"]
        if r["component"] in ("production", "safety"):
            s[r["component"]] += r["value"]
        if r["group"] in ("team", "miner"):
            s[r["group"]] += r["value"]
    s["bonus"] = s["gross"] + s["corrections"]

    wps = [w for w in facts["workplaces"] if f.sec_ok(w["section"])]
    s["m2"] = sum(w["m2"] or 0 for w in wps)
    s["pre_m2"] = sum(w["pre_m2"] or 0 for w in wps)
    s["workplaces"] = sum(1 for w in wps if (w["m2"] or 0) > 0)

    gangs = [g for g in facts["gangs"] if f.sec_ok(g["section"]) and f.type_ok(g["gang_type"])]
    breaking = [g for g in facts["gangs"] if f.sec_ok(g["section"]) and g["gang_type"] == BREAKING]
    s["gangs"] = len(gangs)
    s["breaking_gangs"] = sum(1 for g in breaking if (g["m2"] or 0) > 0)
    s["call_m2"] = None             # not available at Joel (no production call)
    s["employees"] = sum(e["n"] for e in facts["employees"] if f.sec_ok(e["section"])
                         and f.type_ok(facts["gang_types"].get(e["gang"], UNMAPPED)))
    return s


def _sum_summaries(items):
    keys = ["production", "safety", "gross", "corrections", "recoveries", "bonus", "team",
            "miner", "m2", "pre_m2", "excluded_miners", "excluded_other"]
    tot = {k: sum(i[k] for i in items) for k in keys}
    calls = [i["call_m2"] for i in items if i.get("call_m2") is not None]
    tot["call_m2"] = sum(calls) if calls else None
    n = len(items) or 1
    for k in ("gangs", "breaking_gangs", "workplaces", "employees"):
        tot[k] = sum(i[k] for i in items) / n   # monthly average count
    tot["periods"] = len(items)
    tot["partial_periods"] = [i["period"] for i in items if i["partial"]]
    tot["r_per_m2"] = tot["bonus"] / tot["m2"] if tot["m2"] else None
    tot["m2_per_gang"] = (tot["m2"] / n) / tot["breaking_gangs"] if tot["breaking_gangs"] else None
    return tot


# ---------------------------------------------------------------- API functions

def meta():
    ps = periods()
    latest = period_facts(ps[-1])
    sections, types = set(), set()
    for p in ps[-12:]:
        for r in period_facts(p)["payroll"]:
            if r["kind"] != "recovery" and r["gang_type"] in SCOPE:
                sections.add(r["section"])
                types.add(r["gang_type"])
    # Default to the latest fully paid period so deltas aren't dragged down by a partial month.
    end_idx = len(ps) - 1
    while end_idx > 0 and period_facts(ps[end_idx])["partial"]:
        end_idx -= 1
    return {"periods": ps, "sections": sorted(sections), "gang_types": sorted(types),
            "scope_gang_types": sorted(SCOPE),
            "latest_partial": latest["partial"], "latest_paid_ratio": latest["paid_ratio"],
            "default_start": ps[max(0, end_idx - 11)], "default_end": ps[end_idx]}


def kpis(f):
    cur = _sum_summaries([_period_summary(f, p) for p in f.periods])
    prev_f = f.previous()
    prev = _sum_summaries([_period_summary(prev_f, p) for p in prev_f.periods]) if prev_f else None
    return {"start": f.start, "end": f.end, "current": cur, "previous": prev,
            "previous_range": [prev_f.start, prev_f.end] if prev_f else None}


def trend(f):
    out = []
    for p in f.periods:
        s = _period_summary(f, p)
        facts = period_facts(p)
        by_sec = defaultdict(float)
        for w in facts["workplaces"]:
            if f.sec_ok(w["section"]):
                by_sec[w["section"]] += w["m2"] or 0
        s["m2_by_section"] = dict(by_sec)
        out.append(s)
    return out


def bonus_analysis(f):
    by_type = defaultdict(lambda: {"production": 0.0, "safety": 0.0, "employees": 0})
    per_period = []
    for p in f.periods:
        row = {"period": p, "partial": period_facts(p)["partial"], "by_type": defaultdict(float),
               "by_type_split": defaultdict(lambda: {"production": 0.0, "safety": 0.0}),
               "by_section": defaultdict(lambda: {"production": 0.0, "safety": 0.0})}
        for r in _payroll_rows(f, p):
            if r["kind"] == "recovery" or r["component"] not in ("production", "safety"):
                continue
            by_type[r["gang_type"]][r["component"]] += r["value"]
            row["by_type"][r["gang_type"]] += r["value"]
            row["by_type_split"][r["gang_type"]][r["component"]] += r["value"]
            row["by_section"][r["section"]][r["component"]] += r["value"]
        per_period.append(row)

    # Composition of the bonus from the calc-engine snapshots (an estimate; payroll has no split)
    comp = dict.fromkeys(CALC_KEYS, 0.0)
    comp_periods = 0
    comp_by = defaultdict(lambda: dict.fromkeys(CALC_KEYS, 0.0))   # (period, section) -> components
    for p in f.periods:
        facts = period_facts(p)
        if not facts["comp_team"]:
            continue
        comp_periods += 1
        for r in facts["comp_team"]:
            if f.sec_ok(r["section"]) and f.type_ok(facts["gang_types"].get(r["gang"], UNMAPPED)):
                for k in CALC_KEYS:
                    comp[k] += r[k] or 0
                    comp_by[(p, r["section"])][k] += r[k] or 0

    types = sorted(by_type, key=lambda t: -(by_type[t]["production"] + by_type[t]["safety"]))
    return {
        "by_type": [{"gang_type": t, **by_type[t], "total": by_type[t]["production"] + by_type[t]["safety"]}
                    for t in types],
        "per_period": [{"period": r["period"], "partial": r["partial"], "by_type": dict(r["by_type"]),
                        "by_type_split": {k: dict(v) for k, v in r["by_type_split"].items()},
                        "by_section": {k: dict(v) for k, v in r["by_section"].items()}}
                       for r in per_period],
        "composition": comp,
        "composition_periods": comp_periods,
        "composition_by": [{"period": k[0], "section": k[1], **v} for k, v in sorted(comp_by.items())],
    }


def _gang_bonus(f, p):
    """Earned payroll per gang -> {production, safety} (team codes only)."""
    out = defaultdict(lambda: {"production": 0.0, "safety": 0.0})
    for r in _payroll_rows(f, p):
        if r["kind"] == "recovery" or r["group"] != "team":
            continue
        out[r["gang"]][r["component"]] += r["value"]
    return out


def gang_detail(f):
    """One row per gang-link gang per period, with payroll bonus and workplaces."""
    result = []
    for p in f.periods:
        facts = period_facts(p)
        bonus = _gang_bonus(f, p)
        emps = defaultdict(int)
        for e in facts["employees"]:
            emps[e["gang"]] += e["n"]
        wps = defaultdict(list)
        for w in facts["gang_workplaces"]:
            wps[w["gang"]].append(w)
        # Calc-engine split of each gang's bonus, summed over sections.
        calc = defaultdict(lambda: dict.fromkeys(CALC_PARTS, 0.0))
        for c in facts["comp_team"]:
            for k in CALC_PARTS:
                calc[c["gang"]][k] += c[k] or 0.0
        # The m² is the crew's m² (all its gangs share it), so m²/man uses the whole crew's labour.
        crew_lab = defaultdict(int)
        for g in facts["gangs"]:
            if g["crew"]:
                crew_lab[(g["section"], g["crew"])] += emps.get(g["gang"], 0)
        for g in facts["gangs"]:
            if not (f.sec_ok(g["section"]) and f.type_ok(g["gang_type"])):
                continue
            b = bonus.get(g["gang"], {"production": 0.0, "safety": 0.0})
            total = b["production"] + b["safety"]
            m2 = g["m2"] or 0
            result.append({
                "period": p, "section": g["section"], "gang": g["gang"], "gang_type": g["gang_type"],
                "crew": g["crew"], "m2": m2, "call_m2": None, "kpf": None,
                "phys_rate": g["phys_rate"], "employees": emps.get(g["gang"], 0),
                "crew_labour": crew_lab[(g["section"], g["crew"])] if g["crew"] else emps.get(g["gang"], 0),
                "production": b["production"], "safety": b["safety"], "bonus": total,
                "r_per_m2": total / m2 if m2 else None, "sqm_range": sqm_bucket(m2),
                "calc": dict(calc[g["gang"]]) if g["gang"] in calc else dict.fromkeys(CALC_PARTS, 0.0),
                "workplaces": sorted(({k: w[k] for k in ("gang", "workplace", "name", "m2", "call_m2", "phys")}
                                      for w in wps.get(g["gang"], [])), key=lambda w: -(w["m2"] or 0)),
            })
    _flag_outliers(result)
    return result


OUTLIER_Z = 3.0


def _flag_outliers(items):
    """Robust z-score of log(R/m²) within the same period and gang type; |z| > 3 is flagged."""
    groups = defaultdict(list)
    for r in items:
        if r["r_per_m2"] and r["bonus"] > 0:
            groups[(r["period"], r["gang_type"])].append(math.log(r["r_per_m2"]))
    stats = {}
    for k, v in groups.items():
        if len(v) >= 6:
            med = statistics.median(v)
            mad = statistics.median(abs(x - med) for x in v)
            stats[k] = (med, mad)
    for r in items:
        st = stats.get((r["period"], r["gang_type"]))
        r["median_r_per_m2"] = math.exp(st[0]) if st else None
        r["outlier_z"] = None
        r["outlier"] = None
        if st and st[1] > 0 and r["r_per_m2"] and r["bonus"] > 0:
            z = (math.log(r["r_per_m2"]) - st[0]) / (1.4826 * st[1])
            r["outlier_z"] = z
            if z > OUTLIER_Z:
                r["outlier"] = "high"
            elif z < -OUTLIER_Z:
                r["outlier"] = "low"


def crew_performance(f):
    """Crews ranked by m² over the selected months, each crew represented by its stope breaking gang."""
    out = []   # one row per crew per month; the page adds them up for the chosen month/section
    for p in f.periods:
        facts = period_facts(p)
        bonus = _gang_bonus(f, p)
        emps = defaultdict(int)
        for e in facts["employees"]:
            emps[e["gang"]] += e["n"]
        month = {}
        for g in facts["gangs"]:
            if (not g["crew"] or g["gang_type"] != BREAKING
                    or not (f.sec_ok(g["section"]) and f.type_ok(g["gang_type"]))):
                continue
            key = (g["section"], g["crew"])
            m = month.setdefault(key, {"m2": 0.0, "labour": 0, "bonus": 0.0, "gangs": set()})
            m["m2"] = max(m["m2"], g["m2"] or 0)
            m["labour"] += emps.get(g["gang"], 0)
            b = bonus.get(g["gang"], {"production": 0.0, "safety": 0.0})
            m["bonus"] += b["production"] + b["safety"]
            m["gangs"].add(g["gang"])
        for (sec, crew), m in month.items():
            out.append({"period": p, "section": sec, "crew": crew, "m2": m["m2"], "call_m2": None,
                        "labour": m["labour"], "bonus": m["bonus"], "gangs": len(m["gangs"])})
    return out


_labour_cache = {}


def _pcols(p):
    return {r["c"] for r in rows("""SELECT UPPER(COLUMN_NAME) AS c FROM INFORMATION_SCHEMA.COLUMNS
                                     WHERE TABLE_NAME = :t""", t=f"PARTICIPANTSEARN{p}")}


def _team_bonus_cond(cols):
    parts = [f"ISNULL(TRY_CAST({c} AS float), 0) <> 0" for c in
             ("EMPLOYEESTOPETEAMBONUS", "EMPLOYEEEEQUIPPINGBONUS", "EMPLOYEEDRILLERFINALBONUS", "EMPLOYEESAFETYBONUS")
             if c in cols]
    return "(" + " OR ".join(parts) + ")" if parts else "1 = 0"


def _bonus_sum(cols):
    return " + ".join(f"ISNULL(TRY_CAST({c} AS float), 0)" for c in
                      ("EMPLOYEESTOPETEAMBONUS", "EMPLOYEEEEQUIPPINGBONUS", "EMPLOYEEDRILLERFINALBONUS",
                       "EMPLOYEESAFETYBONUS") if c in cols) or "0"


def _labour_period_sql(p):
    """PARTICIPANTSEARN<p> home rows (no officials; a stope team bonus paid): shifts worked per section and wage
    code, and the month's measuring shifts per section (MONTHSHIFTS of the first gang in the section)."""
    if p in _labour_cache:
        return _labour_cache[p]
    _period_ok(p)
    cols = _pcols(p)
    out = {"shifts": [], "measuring": []}
    if cols:
        where = (f"FROM PARTICIPANTSEARN{p} WHERE RTRIM(EMPLOYEETYPE) <> '1 - OFFICIALS' "
                 f"AND RTRIM(GANGTYPE) NOT IN ('', '0') AND {_team_bonus_cond(cols)}")
        shifts_col = "SHIFTS_WORKED" if "SHIFTS_WORKED" in cols else "SHIFTSWORKED"
        out["shifts"] = rows(f"""SELECT RTRIM(SECTION) AS section, UPPER(RTRIM(GANGTYPE)) AS gang_type,
                                        RTRIM(PROCESSCODE) AS processcode, RTRIM(WAGECODE) AS wagecode,
                                        MAX(RTRIM(WAGE_DESCRIPTION)) AS descr, COUNT(*) AS people,
                                        SUM(TRY_CAST({shifts_col} AS float)) AS shifts,
                                        SUM({_bonus_sum(cols)}) AS bonus
                                 {where} GROUP BY SECTION, GANGTYPE, PROCESSCODE, WAGECODE""")
        if "MONTHSHIFTS" in cols:
            out["measuring"] = rows(f"""SELECT section, ms FROM (
                    SELECT RTRIM(SECTION) AS section, TRY_CAST(MONTHSHIFTS AS float) AS ms,
                           ROW_NUMBER() OVER (PARTITION BY SECTION ORDER BY GANG) AS rn {where}) x
                    WHERE rn = 1""")
    _labour_cache[p] = out
    return out


_crew_lab_cache = {}
# Attendance-register day codes meaning sick (Harmony time-and-attendance legend, as at the sister mines):
# sick note Harm Drs C, sick hospital S, sick note pvt Dr c, TB cases f / F, mine accident sick m / hospital M,
# sick OHC PD449 p, sick reporting s, sick leave covid 2, covid side effect 7.
SICK_CODES = "'C', 'S', 'c', 'f', 'F', 'm', 'M', 'p', 's', '2', '7'"


def _lti_count(code):
    """GANGLTI / CREWLTI codes: 'L1' = one lost-time incident (older months '1', '2'); 'D1'..'D4' = dressing cases."""
    c = (code or "").strip().upper()
    if c.startswith("L") and c[1:].isdigit():
        return int(c[1:])
    if c.isdigit():
        return int(c)
    return 0


def _dressing_count(code):
    c = (code or "").strip().upper()
    return int(c[1:]) if c.startswith("D") and c[1:].isdigit() else 0


def _crew_labour_period_sql(p):
    """Crew labour for month p, from the participants' home rows (PARTICIPANTSEARN<p>: no officials, a stope team
    gang type), grouped by section, gang, gang type and wage code; the crew comes from the gang-link snapshot.
    Plus each gang's LTI count and labour as the bonus system counts it."""
    if p in _crew_lab_cache:
        return _crew_lab_cache[p]
    _period_ok(p)
    cols = _pcols(p)
    facts = period_facts(p)
    crew_of = {g["gang"]: g["crew"] for g in facts["gangs"] if g["crew"]}
    types = ", ".join(f"'{t}'" for t in sorted(SCOPE))
    out = {"rows": [], "lti": {}, "glab": {}, "persons": [], "sick": {}}
    if cols:
        def n(c):
            return f"SUM(ISNULL(TRY_CAST({c} AS float), 0))" if c in cols else "CAST(NULL AS float)"
        rep_ind = "EMPLOYEESAFETYREPIND" if "EMPLOYEESAFETYREPIND" in cols else None
        base = (f"FROM PARTICIPANTSEARN{p} WHERE RTRIM(EMPLOYEETYPE) <> '1 - OFFICIALS' "
                f"AND UPPER(RTRIM(GANGTYPE)) IN ({types})")
        persons = rows(f"""
            SELECT RTRIM(SECTION) AS section, UPPER(RTRIM(GANG)) AS gang, RTRIM(EMPLOYEE_NO) AS emp,
                   MAX(CASE WHEN {f'TRY_CAST({rep_ind} AS float) > 0' if rep_ind else '1 = 0'} THEN 1 ELSE 0 END) AS rep
            {base} GROUP BY SECTION, GANG, EMPLOYEE_NO""")
        per_crew = {}       # one entry per person per crew; a safety rep in any of the crew's gangs counts
        for x in persons:
            crew = crew_of.get(x["gang"])
            if not crew:
                continue
            k = (x["section"], crew, x["emp"])
            per_crew[k] = max(per_crew.get(k, 0), x["rep"] or 0)
        out["persons"] = [{"section": k[0], "crew": k[1], "emp": k[2], "rep": v} for k, v in per_crew.items()]
        shifts = "SHIFTS_WORKED" if "SHIFTS_WORKED" in cols else "SHIFTSWORKED"
        rs = rows(f"""
            SELECT RTRIM(SECTION) AS section, UPPER(RTRIM(GANG)) AS gang,
                   UPPER(RTRIM(GANGTYPE)) AS gang_type, RTRIM(WAGECODE) AS wagecode,
                   MAX(RTRIM(WAGE_DESCRIPTION)) AS descr, COUNT(DISTINCT EMPLOYEE_NO) AS employees,
                   {n(rep_ind) if rep_ind else 'CAST(0 AS float)'} AS reps, {n(shifts)} AS shifts, {n(shifts)} AS eff,
                   {n('AWOP_SHIFTS')} AS awop_shifts, MAX(TRY_CAST(MONTHSHIFTS AS float)) AS ms,
                   SUM({_bonus_sum(cols - {'EMPLOYEESAFETYBONUS'})}) AS prod, {n('EMPLOYEESAFETYBONUS')} AS safety,
                   {n('EMPLOYEEAWOPPENALTY')} AS awop_pen, {n('EMPLOYEESAFETYAWOPPENALTY')} AS awop_pen_safety
            {base} GROUP BY SECTION, GANG, GANGTYPE, WAGECODE""")
        for r in rs:
            r["crew"] = crew_of.get(r["gang"])
        out["rows"] = [r for r in rs if r["crew"]]
        # Sick-leave shifts from the attendance register (BONUSSHIFTS, one code per day DAY0..DAY44), per gang and
        # wage code, for the same people (only their home section row). Codes are case-sensitive.
        day = " + ".join(f"CASE WHEN RTRIM(b.DAY{i}) COLLATE Latin1_General_CS_AS IN ({SICK_CODES}) THEN 1 ELSE 0 END"
                         for i in range(45))
        out["sick"] = {(r["section"], r["gang"], r["wagecode"]): r["sick"] for r in rows(f"""
            SELECT x.section, x.gang, x.wagecode, SUM({day}) AS sick
            FROM BONUSSHIFTS b
            JOIN (SELECT RTRIM(EMPLOYEE_NO) AS emp, UPPER(RTRIM(GANG)) AS gang, RTRIM(SECTION) AS section,
                         MAX(RTRIM(WAGECODE)) AS wagecode
                  {base} GROUP BY EMPLOYEE_NO, GANG, SECTION) x
              ON x.emp = RTRIM(b.EMPLOYEE_NO) AND x.gang = UPPER(RTRIM(b.GANG)) AND x.section = RTRIM(b.SECTION)
            WHERE RTRIM(b.PERIOD) = :p
            GROUP BY x.section, x.gang, x.wagecode""", p=p)}
    lcols = {c for c in _cols(f"GANGLINKEARN{p}")}
    if {"GANGSHIFTS", "MONTHSHIFTS"} <= lcols:
        # Gang labour as the bonus system counts it: the gang's shifts ÷ the month's shifts, rounded.
        out["glab"] = {r["gang"]: r["lab"] for r in rows(f"""
            SELECT UPPER(RTRIM(GANG)) AS gang,
                   ROUND(MAX(TRY_CAST(GANGSHIFTS AS float)) / NULLIF(MAX(TRY_CAST(MONTHSHIFTS AS float)), 0), 0) AS lab
            FROM GANGLINKEARN{p} GROUP BY GANG""")}
    out["lti"] = {g["gang"]: _lti_count(g["lti_code"]) for g in facts["gangs"]}
    _crew_lab_cache[p] = out
    return out


def crew_labour(f):
    """Labour Analysis -> Crew Labour: one row per crew x gang x wage code x month, plus per crew-month m²,
    physical-conditions score and LTIs. The page adds them up for the chosen section / month / crew."""
    people, crews = [], []
    with ThreadPoolExecutor(max_workers=6) as ex:      # one SQL query per month: run them side by side
        labs = dict(zip(f.periods, ex.map(_crew_labour_period, f.periods)))
    for p in f.periods:
        lab = labs[p]
        facts = period_facts(p)
        sick = dict(lab.get("sick", {}))
        for r in lab["rows"]:
            if r["crew"] and f.sec_ok(r["section"]) and f.type_ok(r["gang_type"]):
                people.append({"period": p, **r, "sick": sick.pop((r["section"], r["gang"], r["wagecode"]), 0)})
        per = {}

        def new(section, crew):
            return {"period": p, "section": section, "crew": crew, "m2": 0.0, "call": None, "phys": [],
                    "lti": 0, "lab_b": 0.0, "lab_c": 0.0, "lab_t": 0.0, "people": 0, "reps": []}
        for g in facts["gangs"]:
            if not g["crew"] or not f.sec_ok(g["section"]) or not f.type_ok(g["gang_type"]):
                continue
            c = per.setdefault((g["section"], g["crew"]), new(g["section"], g["crew"]))
            lab_g = lab["glab"].get(g["gang"]) or 0
            c["lab_t"] += lab_g
            if g["gang_type"] == BREAKING:
                c["lab_b"] += lab_g
                c["m2"] = max(c["m2"], g["m2"] or 0)
                if g["phys_rate"] is not None:
                    c["phys"].append(g["phys_rate"])     # the crew's Pivot physical-conditions rating
            elif g["gang_type"] == "STOPE CLEANING":
                c["lab_c"] += lab_g
            if (lab["lti"].get(g["gang"]) or 0) > 0:
                c["lti"] += 1
        for x in lab["persons"]:
            if not f.sec_ok(x["section"]):
                continue
            c = per.setdefault((x["section"], x["crew"]), new(x["section"], x["crew"]))
            c["people"] += 1
            if x["rep"]:
                c["reps"].append(x["emp"])
        for c in per.values():
            c["phys"] = sum(c["phys"]) / len(c["phys"]) if c["phys"] else None
            crews.append(c)
    return {"people": people, "crews": crews}


GT_SHORT = {BREAKING: "Breaking", "STOPE CLEANING": "Cleaning", "CENTRE GULLY": "Centre gully",
            "MONOWINCH": "Monowinch", "EQUIPPING": "Equipping"}


def _wp_type(w, rate_type):
    """Joel has no workplace rate type (every workplace is 'STP'), so the type is the REV02 mining factor applied to
    the workplace in the gang-link table, else the bonus table the crew is paid from."""
    if (w.get("dcut") or 0) > 0:
        return "Double cut"
    if (w.get("winze") or 0) > 0 or (w.get("dwinze") or 1) > 1.0001:
        return "Winze"
    if (w.get("ledge") or 0) > 0:
        return "Ledging"
    if (w.get("steep") or 1) > 1.0001:
        return "Steep stope (35°+)"
    if "DRIVE" in (rate_type or "").upper():
        return "Drive (Appendix II)"
    return "Normal stope (Appendix I)"


def gang_compare(f):
    """Gang Analysis -> Compare Gangs and Crew Ranking (one feed, like the sister dashboards), for the selected months
    and all sections / stope team gang types (both tabs have their own section box):
      crews      - one row per crew per month (crews with a stope breaking gang; the crew code is the breaking gang code)
      labour     - per crew x month x gang x wage code (participants, officials excluded)
      workplaces - per crew x month x workplace of the breaking gang.
    A crew is the breaking gang plus the cleaning, centre gully, monowinch and equipping gangs linked to it in
    GANGLINKEARN<P>; the section-average equipping gangs (S_AVG) belong to no crew. Months before 202108 have no crews.

    m2 = the breaking gang's survey m² (before the stoping-width factor); bonus_m2 = WORKPLACETOTALSQM of the same
    workplaces (after the factor); labour = CREWLABOUR (breaking + cleaning, the labour Appendix I / II is looked up
    with); labour_all = GANGSHIFTS ÷ MONTHSHIFTS of every gang of the crew. Calc parts (EMPLOYEE* / EQUIPPING* columns)
    add up to the production bonus, as on Bonus by Component. paid* = payroll (KA + RX, BF, 71 / 71C). saf / saf_full =
    the crew's safety bonus before personal AWOP against what a clean record earns (25% × CREWFULLSTOPINGBONUS × shifts ÷
    month shifts × EMPLOYEEFACTOR × safety-rep rate). Attendance from SHIFTS_WORKED, AWOP_SHIFTS, MONTHSHIFTS."""
    out = {"crews": [], "labour": [], "workplaces": [], "period_labels": {}}
    with ThreadPoolExecutor(max_workers=6) as ex:
        labs = dict(zip(f.periods, ex.map(_crew_labour_period, f.periods)))
    calc_keys = ("stoping", "sweepings", "midmonth", "driller", "awop", "penalty", "safety")
    for p in f.periods:
        facts = period_facts(p)
        out["period_labels"][p] = ("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()[int(p[4:]) - 1]
                                   + "-" + p[2:4])
        if not facts["has_crew_cols"]:
            continue
        lab = labs[p]
        gang_of = {g["gang"]: g for g in facts["gangs"]}
        wp_info = {w["workplace"]: w for w in facts["workplaces"]}
        gwps = defaultdict(list)
        for w in facts["gang_workplaces"]:
            gwps[w["gang"]].append(w)
        crews = {}
        for g in facts["gangs"]:
            if g["crew"] and g["gang_type"] in SCOPE and g["section"] != SAVG:
                crews.setdefault((g["section"], g["crew"]), []).append(g)
        crew_key = {g["gang"]: k for k, gs in crews.items() for g in gs}

        def new():
            return {"paid": 0.0, "paid_prod": 0.0, "paid_drill": 0.0, "paid_saf": 0.0, "saf": 0.0, "saf_full": 0.0,
                    "shifts": 0.0, "poss": 0.0, "awop_sh": 0.0, "people": 0, **dict.fromkeys(calc_keys, 0.0),
                    "pt": defaultdict(int)}
        acc = defaultdict(new)
        for r in facts["payroll"]:
            k = crew_key.get(r["gang"])
            if k and r["kind"] != "recovery" and r["group"] == "team" and r["component"] in ("production", "safety"):
                a = acc[k]
                a["paid"] += r["value"]
                a["paid_saf" if r["component"] == "safety" else "paid_drill" if r["code"] == "BF" else "paid_prod"] += r["value"]
        for x in facts["people"]:
            k = crew_key.get(x["gang"])
            if not k:
                continue
            a, g = acc[k], gang_of[x["gang"]]
            for c in calc_keys:
                a[c] += x[c]
            if g.get("crew_full") and x.get("ms"):
                a["saf"] += x["safety"] - x["awop_safety"]
                a["saf_full"] += (0.25 * g["crew_full"] * (x["shifts"] or 0) / x["ms"]
                                  * (x["emp_factor"] or 1) * (x["rep"] or 1))
        for r in lab["rows"]:
            k = crew_key.get(r["gang"])
            if not k:
                continue
            a = acc[k]
            a["shifts"] += r["shifts"] or 0
            a["poss"] += (r["employees"] or 0) * (r["ms"] or 0)
            a["awop_sh"] += r["awop_shifts"] or 0
            a["pt"][r["gang_type"]] += r["employees"] or 0
            out["labour"].append({"period": p, "section": k[0], "crew": k[1], "gang": r["gang"],
                                  "gtype": GT_SHORT.get(r["gang_type"], r["gang_type"].title()),
                                  "wc": r["wagecode"] or "", "descr": r["descr"] or "", "n": int(r["employees"] or 0),
                                  "shifts": round(r["shifts"] or 0, 1),
                                  "bonus": round((r["prod"] or 0) + (r["safety"] or 0), 2)})
        for x in lab["persons"]:
            if (x["section"], x["crew"]) in crews:
                acc[(x["section"], x["crew"])]["people"] += 1
        for (sec, crew), gs in crews.items():
            brk = [g for g in gs if g["gang_type"] == BREAKING]
            if not brk:
                continue
            b = next((g for g in brk if g["gang"] == crew), brk[0])
            codes = [c for g in gs for c in (g["lti_code"], g["crew_lti_code"])]
            a = acc[(sec, crew)]
            seen, bonus_m2 = set(), 0.0
            for g in brk:
                for w in gwps.get(g["gang"], []):
                    if w["workplace"] in seen:
                        continue
                    seen.add(w["workplace"])
                    info = wp_info.get(w["workplace"], {})
                    adj = info.get("bonus_m2") or 0.0
                    bonus_m2 += adj
                    out["workplaces"].append({"period": p, "section": sec, "crew": crew, "workplace": w["workplace"],
                                              "name": w["name"] or info.get("name") or "",
                                              "wtype": _wp_type(w, b["rate_type"]),
                                              "pre": round(w["m2"] or 0, 1), "adj": round(adj, 1)})
            pt = a["pt"]
            out["crews"].append({
                "period": p, "section": sec, "crew": crew,
                "gangs": ", ".join(sorted(g["gang"] for g in gs if g["gang"] != crew)),
                "rate_type": b["rate_type"] or "",
                "m2": round(max(g["m2"] or 0 for g in brk), 1), "bonus_m2": round(bonus_m2, 1), "wps": len(seen),
                "labour": b["sys_labour"] or sum(lab["glab"].get(g["gang"]) or 0 for g in gs
                                                 if g["gang_type"] in (BREAKING, "STOPE CLEANING")),
                "labour_all": sum(lab["glab"].get(g["gang"]) or 0 for g in gs),
                "table": b["crew_full"] is not None and b["crew_full"] > 0,
                "crew_full": round(b["crew_full"] or 0, 2), "crew_stoping": round(b["crew_stoping"] or 0, 2),
                **{c: round(a[c], 2) for c in calc_keys if c != "awop"}, "awop_pen": round(a["awop"], 2),
                "paid": round(a["paid"], 2), "paid_prod": round(a["paid_prod"], 2),
                "paid_drill": round(a["paid_drill"], 2), "paid_saf": round(a["paid_saf"], 2),
                "sweep": round(a["sweepings"], 2), "saf": round(a["saf"], 2), "saf_full": round(a["saf_full"], 2),
                "shifts": round(a["shifts"], 1), "poss": round(a["poss"], 1), "awop": round(a["awop_sh"], 1),
                "people": a["people"], "people_b": pt[BREAKING], "people_c": pt["STOPE CLEANING"],
                "people_cg": pt["CENTRE GULLY"] + pt["MONOWINCH"], "people_e": pt["EQUIPPING"],
                "lti": max(map(_lti_count, codes), default=0),
                "dress": max(map(_dressing_count, codes), default=0),
                "pivot": b["phys_rate"] is not None and b["phys_rate"] < 90,
                "phys": b["phys_rate"],
            })
    return out


def labour_analysis(f):
    """Rows per month and section for the Labour Analysis tab; the page adds them up for the chosen
    period / section / wage code. m² = survey m², bonus = stope team payroll (same as the dashboard)."""
    shifts, measuring, m2, bonus = [], [], [], []
    for p in f.periods:
        lab = _labour_period(p)
        shifts += [{"period": p, **r} for r in lab["shifts"] if f.sec_ok(r["section"]) and f.type_ok(r["gang_type"] or "")]
        measuring += [{"period": p, **r} for r in lab["measuring"] if f.sec_ok(r["section"])]
        sec_m2 = defaultdict(float)
        for w in period_facts(p)["workplaces"]:
            if f.sec_ok(w["section"]):
                sec_m2[w["section"]] += w["m2"] or 0
        m2 += [{"period": p, "section": s, "m2": v} for s, v in sec_m2.items()]
        sec_b = defaultdict(float)
        for r in _payroll_rows(f, p):
            if r["kind"] != "recovery" and r["component"] in ("production", "safety"):
                sec_b[r["section"]] += r["value"]
        bonus += [{"period": p, "section": s, "bonus": v} for s, v in sec_b.items()]
    return {"shifts": shifts, "measuring": measuring, "m2": m2, "bonus": bonus}


def _disk_cached(kind, loader):
    """Month loader with the same memory + disk cache as the facts: saved in data/cache/<kind>_<month>.pkl and
    reloaded from SQL only when that month's data (fingerprint) or this loader's code changes."""
    import inspect
    version = hashlib.sha1(inspect.getsource(loader).encode()).hexdigest()[:10]
    mem = {}

    def get(p):
        fp = f"{_fingerprints().get(p, 'none')}|{version}|{CODE_VERSION}"
        hit = mem.get(p)
        if hit and hit[0] == fp:
            return hit[1]
        val = _disk_load(p, fp, kind)
        if val is None:
            val = loader(p)
            _disk_save(p, fp, val, kind)
        mem[p] = (fp, val)
        return val

    get.clear = mem.clear
    return get


_labour_period = _disk_cached("labour", _labour_period_sql)
_crew_labour_period = _disk_cached("crewlab", _crew_labour_period_sql)


def section_ranking(f):
    out = []
    secs = set()
    for p in f.periods:
        facts = period_facts(p)
        secs |= {w["section"] for w in facts["workplaces"]}
        secs |= {r["section"] for r in facts["payroll"] if r["kind"] != "recovery" and r["gang_type"] in SCOPE}
    for s in sorted(secs):
        if not f.sec_ok(s):
            continue
        sf = Filters(f.start, f.end, [s], f.gang_types)
        tot = _sum_summaries([_period_summary(sf, p) for p in sf.periods])
        out.append({"section": s, "bonus": tot["bonus"], "production": tot["production"],
                    "safety": tot["safety"], "m2": tot["m2"], "call_m2": tot["call_m2"],
                    "r_per_m2": tot["r_per_m2"],
                    "achievement": tot["m2"] / tot["call_m2"] if tot["call_m2"] else None,
                    "breaking_gangs": tot["breaking_gangs"], "m2_per_gang": tot["m2_per_gang"]})
    out.sort(key=lambda r: (r["r_per_m2"] is None, r["r_per_m2"] or 0))
    return out


SQM_BUCKETS = [(0, 0.0001, "Zero"), (0.0001, 100, "Below 100"), (100, 200, "100 to 200"),
               (200, 250, "200 to 250"), (250, 300, "250 to 300"), (300, 350, "300 to 350"),
               (350, 400, "350 to 400"), (400, 500, "400 to 500"), (500, 1e12, "Greater 500")]


def sqm_bucket(m2):
    for lo, hi, label in SQM_BUCKETS:
        if lo <= (m2 or 0) < hi:
            return label
    return SQM_BUCKETS[-1][2]


def sqm_distribution(f):
    labels = [label for _, _, label in SQM_BUCKETS]
    buckets = {label: {"bucket": label, "gangs": 0, "m2": 0.0, "production": 0.0, "safety": 0.0,
                       "employees": 0, "calc": dict.fromkeys(CALC_PARTS, 0.0)} for label in labels}
    per_period = {p: {"period": p, "counts": {label: 0 for label in labels}, "gangs": 0, "m2": 0.0,
                      "production": 0.0, "safety": 0.0} for p in f.periods}
    for r in gang_detail(f):
        if r["gang_type"] != BREAKING:   # Gang m² Range: breaking gangs only
            continue
        label = sqm_bucket(r["m2"])
        for agg in (buckets[label], per_period[r["period"]]):
            agg["gangs"] += 1
            agg["m2"] += r["m2"]
            agg["production"] += r["production"]
            agg["safety"] += r["safety"]
        buckets[label]["employees"] += r["employees"]
        for k in CALC_PARTS:
            buckets[label]["calc"][k] += r["calc"][k]
        per_period[r["period"]]["counts"][label] += 1
    out = list(buckets.values())
    for b in out:
        b["bonus"] = b["production"] + b["safety"]
        b["avg_bonus_per_gang"] = b["bonus"] / b["gangs"] if b["gangs"] else None
    periods_out = list(per_period.values())
    for r in periods_out:
        r["bonus"] = r["production"] + r["safety"]
    return {"buckets": out, "labels": labels, "per_period": periods_out}


# Outcome buckets per bonus rule (Joel JC_202505_STOPE_REV02), one breaking crew per month, classified from the
# bonus system's own crew settings (GANGLINKEARN) and the crew members' calculation records.
OUTCOMES = {
    "sweepings": [
        ("none", "No penalty — swept to within 8 m", "sweepings within 8.0 m on cycle sweepings measuring day"),
        ("p25", "25% penalty (8.1 m – 10 m)", "between 8.1 m and 10 m: 25% off the total bonus"),
        ("p50", "50% penalty (10.1 m – 12 m)", "between 10.1 m and 12 m: 50% off the total bonus"),
        ("p75", "75% penalty (12.1 m – 14 m)", "between 12.1 m and 14 m: 75% off the total bonus"),
        ("p100", "100% penalty (above 14.1 m)", "above 14.1 m: the whole bonus is lost"),
    ],
    "midmonth": [
        ("none", "No routine-visit penalty", "no ORM / HOD visit found sweepings above 12 m"),
        ("v1", "1 visit above 12 m — 25% penalty", "each routine visit with sweepings above 12 m: 25% off the total bonus"),
        ("v2", "2 visits above 12 m — 50% penalty", "2nd visit: 50%"),
        ("v3", "3 visits above 12 m — 75% penalty", "3rd visit: 75%"),
    ],
    "safety": [
        ("full", "25% — full safety bonus for the whole crew", "+25% on top of the base bonus"),
        ("reduced", "Reduced — some crew members had AWOP", "1 AWOP = −50%, 2 AWOPs = −100% of that person's bonus"),
        ("dressing", "Reduced — dressing / T&R cases", "25% of the safety bonus off per case; 4 cases = 100%"),
        ("lti", "Lost — crew had an LTI", "one LTI forfeits the whole safety bonus"),
        ("pivot", "Lost — Pivot rating below 90%", "average Pivot rating below 90%: the whole safety portion is forfeited"),
        ("other", "Other", "Not matching a policy step"),
    ],
    "physical": [
        ("ok", "Pivot rating 90% or more — safety kept", "average Pivot physical-conditions rating (ventilation, strata, safety) above 90%"),
        ("fail", "Pivot rating below 90% — safety forfeited", "crew, day and night shift and the miner forfeit the whole safety portion"),
        ("na", "No rating", "no Pivot rating recorded for the crew"),
    ],
    "awop": [
        ("none", "No AWOP in the crew", ""),
        ("one", "Crew members with 1 AWOP (none with 2+)", "one AWOP = 50% off that person's total bonus"),
        ("two", "Crew members with 2+ AWOPs", "two AWOPs = 100% off that person's total bonus"),
    ],
    "penalty": [
        ("none", "No penalty", "Appendix III penalty form"),
        ("penalised", "Penalty form applied to the crew", "non-compliance penalty, up to 50%, endorsed by the mine manager"),
    ],
}
EXTRA_FLAGS = [
    ("factor", "Crews paid a mining-conditions factor", "stoping width below 120 cm, channel width 1.3 m+, ledging ×1.35, steep stope ×1.2, winze, double cut"),
    ("swpen", "Crews with a stoping-width penalty", "wider than planned: 5–10 cm −15%, 10–20 cm −25%, 20 cm+ −30%"),
    ("drive", "Crews paid on the drive table", "channel width 2.21 m and higher, double cuts, wide raises"),
    ("rep", "Crews with a safety representative (×1.1)", "appointed safety representative ×1.1"),
]


def _safety_class(g, crew_awop_any):
    pct = g.get("safety_pct")
    phys = g.get("phys_rate")
    ltis = _lti_count(g.get("lti_code")) or _lti_count(g.get("crew_lti_code"))
    dress = _dressing_count(g.get("lti_code")) or _dressing_count(g.get("crew_lti_code"))
    if pct is None:
        return "other"
    if pct <= -99.9:
        if ltis:
            return "lti"
        if phys is not None and phys < 90:
            return "pivot"
        return "dressing" if dress >= 4 else "other"
    if pct < 0:
        return "dressing" if dress else "other"
    return "reduced" if crew_awop_any else "full"


def _gang_flags(gang_wps):
    factor = swpen = False
    for w in gang_wps:
        if ((w.get("sw_factor") or 1) > 1.0001 or (w.get("cw") or 0) > 0 or (w.get("ledge") or 0) > 0
                or (w.get("steep") or 1) > 1.0001 or (w.get("winze") or 0) > 0 or (w.get("dwinze") or 1) > 1.0001
                or (w.get("dcut") or 0) > 0):
            factor = True
        if (w.get("sw_pen") or 0) < 0:
            swpen = True
    return factor, swpen


def _lost_safety(x, g):
    """Safety bonus a person did not get because of the crew's safety penalty (estimate): 25% of the crew's table
    base (CREWFULLSTOPINGBONUS) × shifts ÷ month shifts × the person's factor × safety-rep rate × AWOP, × penalty %."""
    pct = g.get("safety_pct") or 0
    if pct >= 0 or x.get("savg") or not g.get("crew_full") or not x.get("ms"):
        return 0.0
    full = 0.25 * g["crew_full"] * (x["shifts"] or 0) / x["ms"] * (x["emp_factor"] or 1) * (x["rep"] or 1)
    full *= max(0.0, 1 + (x["awop_pct"] or 0) / 100)
    return max(0.0, full * min(1.0, -pct / 100) - 0.0)


def bonus_outcomes(f):
    """Breaking crews (one stope-breaking gang per month) per bonus outcome, with the rand involved."""
    counts = {comp: {key: {"people": 0, "rand": 0.0} for key, _, _ in buckets}
              for comp, buckets in OUTCOMES.items()}
    flags = {key: {"people": 0, "rand": 0.0} for key, _, _ in EXTRA_FLAGS}
    total_people = 0
    periods_used = 0
    for p in f.periods:
        facts = period_facts(p)
        if not facts["people"] or not facts["has_crew_cols"]:
            continue
        periods_used += 1
        ginfo = {g["gang"]: g for g in facts["gangs"]}
        gwps = defaultdict(list)
        for w in facts["gang_workplaces"]:
            gwps[w["gang"]].append(w)
        members = defaultdict(list)
        for x in facts["people"]:
            gt = facts["gang_types"].get(x["gang"], UNMAPPED)
            if gt == BREAKING and f.sec_ok(x["section"]) and f.type_ok(gt):
                members[x["gang"]].append(x)
        for gang, ms in members.items():
            g = ginfo.get(gang)
            if not g or not sum(m["stoping"] for m in ms):
                continue
            total_people += 1
            s = lambda k: sum(m[k] or 0 for m in ms)  # noqa: E731
            awop_min = min((m["awop_pct"] or 0) for m in ms)
            awop_any = awop_min <= -49
            sp = g.get("sweep_pct") or 0
            out = {"sweepings": "none" if sp > -1 else "p25" if sp > -26 else "p50" if sp > -51 else "p75" if sp > -76 else "p100"}
            mp = g.get("mm_pct") or 0
            out["midmonth"] = "none" if mp > -1 else "v1" if mp > -26 else "v2" if mp > -51 else "v3"
            out["safety"] = _safety_class(g, awop_any)
            phys = g.get("phys_rate")
            out["physical"] = "na" if phys is None else "ok" if phys >= 90 else "fail"
            out["awop"] = "two" if awop_min <= -99 else "one" if awop_any else "none"
            out["penalty"] = "penalised" if s("penalty") < -0.005 else "none"
            lost = sum(_lost_safety(m, g) for m in ms)
            rand = {"sweepings": s("sweepings"), "midmonth": s("midmonth"), "safety": s("safety"),
                    "physical": -lost if out["physical"] == "fail" else s("safety"),
                    "awop": s("awop") + s("awop_safety"), "penalty": s("penalty")}
            for comp, key in out.items():
                counts[comp][key]["people"] += 1
                counts[comp][key]["rand"] += rand[comp]
            factor, swpen = _gang_flags(gwps.get(gang, []))
            fl = [k for k, on in (("factor", factor), ("swpen", swpen),
                                  ("drive", (g.get("rate_type") or "").upper().startswith("DRIVE")),
                                  ("rep", any((m["rep"] or 1) > 1.0001 for m in ms))) if on]
            for key in fl:
                flags[key]["people"] += 1
    return {
        "total_people": total_people,
        "periods": periods_used,
        "components": [{"component": comp,
                        "rows": [{"key": key, "label": label, "rule": rule, **counts[comp][key]}
                                 for key, label, rule in buckets]}
                       for comp, buckets in OUTCOMES.items()],
        "flags": [{"key": key, "label": label, "rule": rule, **flags[key]}
                  for key, label, rule in EXTRA_FLAGS],
    }


# ---------------------------------------------------------------- policy simulator

# JC_202505_STOPE_REV02 values, used to flag where the system's settings differ from the policy document.
POLICY = {
    "team_leader_factor": 2.0,        # 11.1
    "safety_rep_factor": 1.1,         # 11.3
    "miners_assistant_factor": 1.2,   # 11.4
    "cgmw_supervisor_factor": 1.5,    # 11.5 (centre gully and mono winch crews only)
    "safety_pct": 25,                 # 2.1
    "cgmw_share": 100,                # 7.3 "the average bonus of the panels"
    "equipping_share": 70,            # 7.4
    "awop1_pct": 50, "awop2_pct": 100,  # 16
    "midmonth_visit_pct": 25,         # ORM / HOD routine visits: 25% per visit (50%, 75%)
}


def system_parameters(p):
    """The bonus system's own settings for period p (RATES / FACTORS tables)."""
    def load():
        rates = defaultdict(list)
        for r in rows("""
            SELECT RTRIM(RATE_TYPE) AS t, RTRIM(LOW_VALUE) AS lo, RTRIM(HIGH_VALUE) AS hi, RTRIM(RATE) AS rate
            FROM RATES WHERE RTRIM(PERIOD) = :p""", p=p):
            rates[r["t"]].append(r)
        factors = {r["v"]: r["x"] for r in rows(
            "SELECT RTRIM(VARNAME) AS v, RTRIM(VARVALUE) AS x FROM FACTORS WHERE RTRIM(PERIOD) = :p", p=p)}

        def num(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        def lookup(t, lo):
            for r in rates.get(t, []):
                if r["lo"] == lo:
                    return num(r["rate"])
            return None

        def band(t):
            return sorted(({"low": num(r["lo"]), "high": num(r["hi"]), "rate": num(r["rate"])}
                           for r in rates.get(t, []) if num(r["lo"]) is not None), key=lambda b: b["low"])

        sup = {r["lo"]: num(r["rate"]) for r in rates.get("SUPERVISION RATE", [])}
        gt_perc = {r["lo"]: num(r["rate"]) for r in rates.get("GANGTYPE PERCENTAGE", [])}
        safety_rate = num(factors.get("MINE_SAFETYRATE"))
        return {
            "period": p,
            "safety_pct": (safety_rate * 100) if safety_rate else 25,
            "awop1_pct": -(lookup("AWOP PENALTY PERCENTAGE", "1") or -50),
            "awop2_pct": -(lookup("AWOP PENALTY PERCENTAGE", "2") or -100),
            "midmonth_pct": -(lookup("MIDMONTH PENALTY PERCENTAGE", "1") or -25),
            "midmonth_steps": len([r for r in rates.get("MIDMONTH PENALTY PERCENTAGE", []) if (num(r["rate"]) or 0) < 0]),
            "safety_rep_rate": (lookup("SAFETYREP RATE", "1") or 1.1) - 1,
            "supervision": sup,
            "team_leader_factor": max((v for v in sup.values() if v and v >= 1.9), default=2.0),
            "cgmw_supervisor_factor": max((v for v in sup.values() if v and 1.4 <= v < 1.9), default=1.5),
            "miners_assistant_factor": max((v for v in sup.values() if v and 1.1 < v < 1.4), default=1.2),
            "gangtype_perc": gt_perc,
            "cgmw_pct": round(100 * (gt_perc.get("CENTRE GULLY") or 0.7)),
            "equip_pct": round(100 * (gt_perc.get("EQUIPPING") or num(factors.get("MINE_EQUIPPINGRATE")) or 0.7)),
            "ledging_factor": 1 + (lookup("LEDGING RATE", "1") or 0.35),
            "steep_factor": max((b["rate"] or 1) for b in band("STEEP STOPE RATE")) if band("STEEP STOPE RATE") else 1.2,
            "stopewidth_table": band("STOPEWIDTH RATE"),
            "stopewidth_penalties": band("ALLOCATED STOPEWIDTH RATE"),
            "channel_width_table": band("CHANNEL WIDTH FACTOR"),
            "sweepings_penalties": band("SWEEPINGS PENALTY PERCENTAGE"),
            "winze": band("WINZE RATE"), "difficult_winze": band("DIFFICULT WINZE RATE"),
            "double_cut": lookup("DOUBLE CUT RATE", "1"), "drive_crew": lookup("DRIVE CREW RATE", "1"),
            "physical_conditions": band("PHYSICAL CONDITIONS PENALTY PERCENTAGE"),
            "pillar_pct": lookup("PILLAR PENALTY PERCENTAGE", "1"),
            "rgm_rate": lookup("RGM RATE", "1"),
            "miner_factor": num(factors.get("MINE_MINERFACTOR")),
            "miner_cap": num(factors.get("MINE_NIGHTSHIFTCAP")),
        }
    return _cached(("sysparams", p), load, ttl=LATEST_TTL)


def simulator_data(f):
    """Per-person records for the policy simulator, anchored to what payroll paid.

    Each record carries the person's real payroll (production KA + BF + RX, safety 71) and the calc engine's
    parts, so the browser can apply lever changes as increments (Joel's formula, verified on the records):
      production = (base + sweepings penalty + ORM-visit penalty) x safety-rep rate x (1 + AWOP%) + penalty + driller
      safety     = safety base x (1 + AWOP%)          (safety base = 25% of the table bonus, pro-rata, x factors)
    base = table bonus x mining factors x shifts / month shifts x participation share x appointment factor.
    Only fully paid periods are used.
    """
    periods = [p for p in f.periods if not period_facts(p)["partial"]]
    cols = ["period", "section", "gang_type", "gang", "emp", "paid_prod", "paid_safety", "paid_driller", "has_calc",
            "base", "sweep", "midmonth", "driller", "penalty", "awop_pct", "safety_base", "rep_rate",
            "supervision", "share", "factor", "wagecode", "prod_calc", "safety_calc", "savg"]
    data = {c: [] for c in cols}
    m2 = defaultdict(float)
    disc = {"calc_minus_paid": 0.0, "paid_without_calc": 0.0, "calc_without_paid": 0.0,
            "driller_paid": 0.0, "driller_people": 0, "midmonth_crews": 0, "midmonth_rand": 0.0,
            "rgm_workplaces": 0, "pillar_workplaces": 0, "cw_221_239": 0, "sup15_equipping_people": 0,
            "sup15_equipping_rand": 0.0, "pivot_crews": 0, "pivot_lost": 0.0, "crews": 0,
            "cgmw_people": 0, "sup_override_people": 0, "sup_override_rand": 0.0, "sup_override_codes": set()}

    for p in periods:
        facts = period_facts(p)
        sys_sup = system_parameters(p)["supervision"]
        gang_info = {g["gang"]: g for g in facts["gangs"]}
        for w in facts["workplaces"]:
            if f.sec_ok(w["section"]):
                m2[(p, w["section"])] += w["m2"] or 0
        counted_wp = set()
        for w in facts["gang_workplaces"]:
            g = gang_info.get(w["gang"], {})
            if g.get("gang_type") not in SCOPE or not f.sec_ok(g.get("section")) or w["workplace"] in counted_wp:
                continue
            counted_wp.add(w["workplace"])
            disc["rgm_workplaces"] += (w["rgm"] or 1) > 1.0001
            disc["pillar_workplaces"] += (w["pillar"] or 0) < 0
        for w in facts["workplaces"]:
            if f.sec_ok(w["section"]) and (w["m2"] or 0) > 0 and 221 <= (w["channel_width"] or 0) < 240:
                disc["cw_221_239"] += 1
        for g in facts["gangs"]:
            if g["gang_type"] == BREAKING and f.sec_ok(g["section"]) and g["crew"] and facts["has_crew_cols"]:
                disc["crews"] += 1
                if (g["mm_pct"] or 0) < 0:
                    disc["midmonth_crews"] += 1
                if (g["safety_pct"] or 0) <= -99.9 and g["phys_rate"] is not None and g["phys_rate"] < 90 \
                        and not _lti_count(g["lti_code"]):
                    disc["pivot_crews"] += 1

        # Calc parts per person+gang (a person can have several home rows; sum them).
        calc = {}
        for x in facts["people"]:
            key = f"{x['emp']}|{x['gang']}"
            c = calc.get(key)
            if c is None:
                calc[key] = dict(x)
                continue
            for k in ("stoping", "stoping_net", "eq_prod", "sweepings", "midmonth", "driller", "penalty", "safety_base",
                      "ka", "rx", "safety", "production", "awop", "awop_safety", "shifts"):
                c[k] += x[k] or 0

        # Records follow payroll exactly as the dashboard does (payroll section + gang type), so
        # "Current" equals the dashboard's stope team bonus to the cent.
        for key, paid in facts["emp_paid"].items():
            emp, gang = key.split("|", 1)
            gt = facts["gang_types"].get(gang, UNMAPPED)
            if not (f.sec_ok(paid["section"]) and f.type_ok(gt)):
                continue
            x = calc.get(key)
            paid_total = paid["production"] + paid["safety"]
            disc["driller_paid"] += paid["driller"]
            disc["driller_people"] += abs(paid["driller"]) > 0.005
            row = {c: 0 for c in cols}
            row.update({"period": p, "section": paid["section"], "gang_type": gt, "gang": gang, "emp": emp,
                        "paid_prod": paid["production"], "paid_safety": paid["safety"], "paid_driller": paid["driller"],
                        "supervision": 1.0, "share": 1.0, "factor": 1.0, "rep_rate": 0.0, "wagecode": ""})
            if x is None:
                disc["paid_without_calc"] += paid_total
            else:
                g = gang_info.get(gang, {})
                rep = x["rep"] or 1.0
                sup = x["supervision"] or 1.0
                share = x["share"] or 1.0
                if x["savg"]:
                    share = (POLICY["equipping_share"] / 100)       # their RX is 70% of the panels' average
                    base = x["eq_prod"] / rep if rep else x["eq_prod"]
                    sweep = mm = 0.0
                    fac = 1.0
                else:
                    gross = x["stoping_net"] - x["sweepings"] - x["midmonth"]
                    base, sweep, mm = gross, x["sweepings"], x["midmonth"]
                    fac = g.get("factor") or 1.0
                if gt == "EQUIPPING" and abs(sup - 1.5) < 1e-6:
                    disc["sup15_equipping_people"] += 1
                    disc["sup15_equipping_rand"] += (paid_total - paid["driller"]) * (1 - 1 / 1.5)
                if gt in ("CENTRE GULLY", "MONOWINCH"):
                    disc["cgmw_people"] += 1
                want = sys_sup.get(x["wagecode"] or "")
                if want and abs(sup - want) > 1e-6:      # appointment factor differs from the system's own rate table
                    disc["sup_override_people"] += 1
                    disc["sup_override_rand"] += (paid_total - paid["driller"]) * (1 - want / sup)
                    disc["sup_override_codes"].add(f"{x['wagecode']} ×{sup:g} (table ×{want:g})")
                disc["calc_minus_paid"] += x["production"] + x["safety"] - paid_total
                row.update({"has_calc": 1, "base": base, "sweep": sweep, "midmonth": mm,
                            "driller": x["driller"], "penalty": x["penalty"], "awop_pct": x["awop_pct"] or 0,
                            "safety_base": (x["safety_base"] / rep) if rep else x["safety_base"],
                            "rep_rate": rep - 1, "supervision": sup, "share": share, "factor": fac,
                            "wagecode": x["wagecode"] or "", "prod_calc": x["production"], "safety_calc": x["safety"],
                            "savg": 1 if x["savg"] else 0})
            for c in cols:
                data[c].append(row[c])
        # Calc says these people earned something payroll never paid (recalculated after payment).
        for key, x in calc.items():
            if key in facts["emp_paid"]:
                continue
            gt = facts["gang_types"].get(x["gang"], UNMAPPED)
            if f.sec_ok(x["section"]) and f.type_ok(gt):
                disc["calc_without_paid"] += x["production"] + x["safety"]

    latest = system_parameters(periods[-1]) if periods else None
    disc["sup_override_codes"] = sorted(disc["sup_override_codes"])
    return {
        "periods": periods,
        "excluded_partial": [p for p in f.periods if p not in periods],
        "columns": cols,
        "data": data,
        "m2": [{"period": k[0], "section": k[1], "m2": v} for k, v in m2.items()],
        "params": latest,
        "policy": POLICY,
        "discrepancies": disc,
    }


# ---------------------------------------------------------------- safety tab

_safety_cache = {}


def _safety_period_sql(p):
    """Month p: each workplace's type (stoping, ledging, reef reclamation) from PRODUCTIONEARN."""
    if p in _safety_cache:
        return _safety_cache[p]
    _period_ok(p)
    out = {"wtype": {}}
    for w in period_facts(p)["workplaces"]:
        st, le, ex = w.get("stope_m2") or 0, w.get("ledge_m2") or 0, w.get("extra_m2") or 0
        out["wtype"][w["workplace"]] = ("Ledging" if le > st else "Stoping" if st > 0
                                        else "Reef reclamation" if ex > 0 else "Stoping")
    _safety_cache[p] = out
    return out


_safety_period = _disk_cached("safety", _safety_period_sql)


def safety_analysis(f):
    """Safety tab: safety bonus paid (payroll code 71), safety bonus lost to the safety rules, and each crew's
    incidents. Joel: the safety bonus is 25% of the base bonus; one LTI forfeits it, each dressing / T&R case takes
    25% of it, and an average Pivot rating below 90% forfeits it. Lost = what the person would have been paid
    without the crew's safety penalty (estimate, see _lost_safety). One record per crew per month (its gangs).
    Field names follow the shared contract: 's54' = dressing cases, 'fatal' = Pivot below 90%."""
    monthly, crew_months, wage, wps = [], [], [], []
    for p in f.periods:
        facts = period_facts(p)
        sp = _safety_period(p)
        lab = _crew_labour_period(p)
        bonus = _gang_bonus(f, p)
        crew_gangs = defaultdict(list)
        for g in facts["gangs"]:
            if g["crew"] and f.sec_ok(g["section"]) and f.type_ok(g["gang_type"]):
                crew_gangs[(g["section"], g["crew"])].append(g)
        gang_crew = {g["gang"]: k for k, gl in crew_gangs.items() for g in gl}
        ginfo = {g["gang"]: g for g in facts["gangs"]}
        lost = defaultdict(float)
        lost_wc = defaultdict(float)
        lost_people = defaultdict(int)
        for x in facts["people"]:
            ck = gang_crew.get(x["gang"])
            g = ginfo.get(x["gang"])
            if ck is None or g is None:
                continue
            amt = _lost_safety(x, g)
            if amt > 0.005:
                lost[ck] += amt
                lost_wc[(ck, x.get("wagecode") or "")] += amt
                lost_people[ck] += 1
        paid_m = lost_m = 0.0
        lti_m = dress_m = pivot_m = crews_inc = 0
        for ck, gl in crew_gangs.items():
            brk = next((g for g in gl if g["gang_type"] == BREAKING), gl[0])
            ltis = max([_lti_count(g["lti_code"]) for g in gl] or [0])
            dress = max([_dressing_count(g["lti_code"]) for g in gl] or [0])
            pen = brk.get("safety_pct") or 0
            pivot = 1 if (brk.get("phys_rate") is not None and brk["phys_rate"] < 90 and pen <= -99.9
                          and facts["has_crew_cols"]) else 0
            paid = sum(bonus.get(g["gang"], {}).get("safety", 0.0) for g in gl)
            paid_prod = sum(bonus.get(g["gang"], {}).get("production", 0.0) for g in gl)
            m2_by_type = defaultdict(float)
            for w in facts["gang_workplaces"]:
                if w["gang"] == brk["gang"]:
                    t = sp["wtype"].get(w["workplace"], "Stoping")
                    m2_by_type[t] += w["m2"] or 0
                    wps.append({"period": p, "section": ck[0], "crew": ck[1], "workplace": w["workplace"],
                                "name": w.get("name") or "", "wtype": t, "m2": round(w["m2"] or 0, 1),
                                "hit": bool(ltis or dress or pivot)})
            people = sum(r["employees"] for r in lab["rows"] if r["section"] == ck[0] and r["crew"] == ck[1])
            reps = sum(r["reps"] or 0 for r in lab["rows"] if r["section"] == ck[0] and r["crew"] == ck[1])
            descr = brk.get("lti_descr") or ("Pivot physical conditions below 90%" if pivot else "")
            crew_months.append({
                "period": p, "section": ck[0], "crew": ck[1],
                "wtype": max(m2_by_type, key=m2_by_type.get) if m2_by_type else "—",
                "ltis": ltis, "s54": dress, "fatal": pivot, "inc": ltis + dress + pivot,
                "descr": descr, "pen": pen, "phys": brk.get("phys_rate"),
                "paid": round(paid, 2), "paid_prod": round(paid_prod, 2), "lost": round(lost[ck], 2),
                "lost_people": lost_people[ck], "people": people, "rep": reps > 0, "m2": brk["m2"] or 0})
            paid_m += paid
            lost_m += lost[ck]
            lti_m += ltis
            dress_m += dress
            pivot_m += pivot
            crews_inc += 1 if ltis + dress + pivot else 0
        for r in lab["rows"]:
            if (r["section"], r["crew"]) in crew_gangs and f.type_ok(r["gang_type"]):
                wage.append({"period": p, "section": r["section"], "crew": r["crew"], "wc": r["wagecode"], "descr": r["descr"],
                             "n": r["employees"], "reps": r["reps"] or 0, "paid": round(r["safety"] or 0, 2),
                             "lost": round(lost_wc.pop(((r["section"], r["crew"]), r["wagecode"]), 0.0), 2)})
        monthly.append({"period": p, "partial": facts["partial"], "paid": round(paid_m, 2), "lost": round(lost_m, 2),
                        "crews": len(crew_gangs), "crews_inc": crews_inc, "ltis": lti_m, "s54": dress_m, "fatal": pivot_m})
    return {"periods": list(f.periods), "monthly": monthly, "crew_months": crew_months, "wage": wage, "workplaces": wps}


def period_performance(f):
    """Month-by-month figures for the Forecast tab (performance vs target). One row per month:
    actual (survey) m², planned m² (n/a at Joel), breaking gangs with m², stope team people paid,
    stope team bonus (payroll) and the month's measuring shifts."""
    out = []
    for p in f.periods:
        s = _period_summary(f, p)
        ms = [r["ms"] for r in _labour_period(p)["measuring"] if r["ms"] and f.sec_ok(r["section"])]
        out.append({"period": p, "partial": s["partial"], "m2": s["m2"], "planned_m2": s["call_m2"],
                    "breaking_gangs": s["breaking_gangs"], "people": s["employees"],
                    "bonus": s["bonus"], "production": s["production"], "safety": s["safety"],
                    "meas_shifts": sum(ms) / len(ms) if ms else None})
    return out


def forecast(f, horizon=6):
    """Linear trend x seasonal index (by calendar month) on monthly bonus and m².

    Uses every complete period up to the filter end (ignores the filter start so the model has
    enough history); partially paid periods are excluded from the fit.
    """
    hist = [_period_summary(f, p) for p in f.all_periods if p <= f.end]
    fit = [h for h in hist if not h["partial"]]
    result = {"history": [{"period": h["period"], "bonus": h["bonus"], "m2": h["m2"],
                           "partial": h["partial"]} for h in hist]}
    if len(fit) < 12:
        result["error"] = "Need at least 12 complete periods"
        return result

    def month_idx(p):
        return int(p[:4]) * 12 + int(p[4:]) - 1

    def model(key):
        xs = [month_idx(h["period"]) for h in fit]
        ys = [h[key] for h in fit]
        n = len(xs)
        mx, my = sum(xs) / n, sum(ys) / n
        sxx = sum((x - mx) ** 2 for x in xs)
        slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx else 0
        icpt = my - slope * mx
        ratios = defaultdict(list)
        for x, y in zip(xs, ys):
            t = icpt + slope * x
            if t > 0:
                ratios[x % 12].append(y / t)
        season = {m: (sum(v) / len(v)) for m, v in ratios.items()}
        norm = sum(season.values()) / len(season) if season else 1
        season = {m: v / norm for m, v in season.items()}
        resid = [y - (icpt + slope * x) * season.get(x % 12, 1) for x, y in zip(xs, ys)]
        sd = statistics.pstdev(resid) if len(resid) > 1 else 0
        return slope, icpt, season, sd

    last = month_idx(hist[-1]["period"])
    proj = []
    models = {k: model(k) for k in ("bonus", "m2")}
    for i in range(1, horizon + 1):
        x = last + i
        row = {"period": f"{x // 12}{x % 12 + 1:02d}"}
        for k, (slope, icpt, season, sd) in models.items():
            v = (icpt + slope * x) * season.get(x % 12, 1)
            row[k], row[k + "_lo"], row[k + "_hi"] = v, v - 1.96 * sd, v + 1.96 * sd
        proj.append(row)
    result["forecast"] = proj
    result["model"] = {k: {"slope_per_month": m[0], "season": m[2], "resid_sd": m[3]}
                       for k, m in models.items()}
    result["fit_periods"] = len(fit)
    return result
