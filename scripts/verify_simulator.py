"""Check the policy simulator's formula (a Python port of simModel in index.html) on real data (Joel).

Each test moves one lever and compares the simulator's change with a figure worked out directly from the
calc records, e.g. "+10% on the bonus tables adds exactly 10% of everyone's calculated bonus (without the
driller bonus)". If the JavaScript formula changes, change port_model() here too.

Usage: .venv\\Scripts\\python scripts\\verify_simulator.py [start end]
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from web import queries  # noqa: E402

if len(sys.argv) >= 3:
    start, end = sys.argv[1:3]
else:
    m = queries.meta()
    start, end = m["default_start"], m["default_end"]
sim = queries.simulator_data(queries.Filters(start, end))
D, P = sim["data"], sim["params"]
n = len(D["emp"])

DEF = {"rate": 0, "safety": P["safety_pct"], "tl": P["team_leader_factor"], "cs": P["cgmw_supervisor_factor"],
       "ma": P["miners_assistant_factor"], "rep": round(P["safety_rep_rate"] * 100) / 100, "mining": 100,
       "cgmw": P["cgmw_pct"], "equip": P["equip_pct"], "awop1": P["awop1_pct"], "awop2": P["awop2_pct"],
       "sweep": 100, "mm": P["midmonth_pct"], "cgmwFull": False, "drillerOff": False}


def port_model(L, i):
    if not D["has_calc"][i]:
        return 0.0, 0.0
    B, W, M, Pn, Dr = D["base"][i], D["sweep"][i], D["midmonth"][i], D["penalty"][i], D["driller"][i]
    A, Sb, R = D["awop_pct"][i] / 100, D["safety_base"][i], D["rep_rate"][i]
    T, Sh, F, gt = D["supervision"][i] or 1, D["share"][i] or 1, D["factor"][i] or 1, D["gang_type"][i]
    near = lambda a, b: abs(a - b) < 1e-6  # noqa: E731
    Tn = L["tl"] if near(T, P["team_leader_factor"]) else L["cs"] if near(T, P["cgmw_supervisor_factor"]) \
        else L["ma"] if near(T, P["miners_assistant_factor"]) else T
    cg = gt in ("CENTRE GULLY", "MONOWINCH")
    Shn = (1 if L["cgmwFull"] else L["cgmw"] / 100) if cg else L["equip"] / 100 if gt == "EQUIPPING" else Sh
    Fn = 1 + (F - 1) * L["mining"] / 100
    common = (1 + L["rate"] / 100) * (Tn / T) * (Shn / Sh)
    fac = Fn / F if F > 0 else 1
    B2 = B * common * fac
    W2 = W * common * fac * (L["sweep"] / 100)
    M2 = M * common * fac * (L["mm"] / P["midmonth_pct"])
    A2 = -L["awop2"] / 100 if A <= -0.99 else -L["awop1"] / 100 if A <= -0.49 else 0
    R2 = L["rep"] if R > 0 else 0
    prod = (B2 + W2 + M2) * (1 + R2) * (1 + A2) + Pn * common + (0 if L["drillerOff"] else Dr)
    SB = Sb * common * (L["safety"] / P["safety_pct"]) * (1 + R2) * (1 + A2)
    return prod, SB


def delta(changes):
    L = {**DEF, **changes}
    return sum(sum(port_model(L, i)) - sum(port_model(DEF, i)) for i in range(n))


def total(fn):
    return sum(fn(i) for i in range(n) if D["has_calc"][i])


def calc(i):
    return D["prod_calc"][i] + D["safety_calc"][i]


def tl(i):
    return abs((D["supervision"][i] or 1) - P["team_leader_factor"]) < 1e-6


tests = [
    ("Unchanged settings -> no change", delta({}), 0.0, 0.0),
    ("Model at current settings reproduces the calc (production + safety)",
     total(lambda i: sum(port_model(DEF, i))), total(calc), 0.005),
    ("Bonus tables +10% -> +10% of calc bonus without the driller bonus", delta({"rate": 10}),
     0.10 * total(lambda i: calc(i) - D["driller"][i]), 0.005),
    ("Safety 25 -> 30% -> +1/5 of safety", delta({"safety": 30}), 0.2 * total(lambda i: D["safety_calc"][i]), 0.005),
    ("Team leader 2.0 -> 2.2 -> +10% of team leaders' bonus (without driller)", delta({"tl": 2.2}),
     total(lambda i: (calc(i) - D["driller"][i]) * 0.1 if tl(i) else 0), 0.005),
    ("Centre gully & monowinch at 100% -> +3/7 of their bonus", delta({"cgmwFull": True}),
     total(lambda i: (calc(i) - D["driller"][i]) * (1 / (D["share"][i] or 1) - 1)
           if D["gang_type"][i] in ("CENTRE GULLY", "MONOWINCH") else 0), 0.005),
    ("No driller bonus -> minus the calc driller bonus", delta({"drillerOff": True}), -total(lambda i: D["driller"][i]), 0.0),
]
fails = 0
print(f"{n} person records, {start}..{end}\n")
for name, got, want, rel in tests:
    ok = abs(got - want) <= max(1.0, abs(want) * rel)
    fails += not ok
    print(f"{'OK ' if ok else 'FAIL'} {name}: simulator {got:,.2f} vs expected {want:,.2f}")
print("\nAll simulator checks passed" if not fails else f"\n{fails} check(s) failed")
