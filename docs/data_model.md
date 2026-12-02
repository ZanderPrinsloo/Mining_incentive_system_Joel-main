# Joel data model (STPTM13000) — verified findings

Database `STPTM13000` on `localhost\MSSQLSERVER01`, business unit `JC` (matches policy ID
`JC_202505_STOPE_REV02`). Payroll periods 202101–202107, 202110 and 202203–202610 (64 months with a full set of
snapshot tables). Every claim below was checked with the scripts in `scripts/` (re-run them after any data refresh).

## Sources

| What | Source | Notes |
|---|---|---|
| **Real payroll (canonical)** | `PAYROLL` | One row per payment send. Anchor every rand figure here. |
| Calc engine output (estimate) | `PARTICIPANTSEARN<P>`, `MINERSEARN<P>` | Frozen per-period snapshots of the `*EARNv` calc views. |
| Survey production | `PRODUCTIONEARN<P>` | Per-workplace m², widths, sweepings, Pivot rating. |
| Gang ↔ workplace link | `GANGLINKEARN<P>` | Gang type, crew, crew m² / labour / efficiency, crew penalty %, LTI / dressing indicator. |
| Gang-type history | `GANGLINK` | Period × gang × gang type (fallback only). |
| Rates | `RATES`, `FACTORS`, `MATRIX` | `MATRIX` = Appendix I (STOPE TEAM BONUS) and Appendix II (DRIVE CREW BONUS) tables by m² × labour. |

Not present at Joel (exist at Mponeng): `SECTIONLINKINGEARN<P>`, `CREWS`, `SECTIONLINKING`. All Joel participants
are gang-linked, so they are not needed.

## PAYROLL

Earnings codes (`EARNINGSCODES`), classified by `PAYROLL.TABLENAME`:

| Code | TABLENAME | Meaning | Calc column | Dashboard |
|---|---|---|---|---|
| `KA` | PARTICIPANTSEARN | Stope team production bonus | `EMPLOYEESTOPETEAMBONUS` | production |
| `BF` | PARTICIPANTSEARN | Driller bonus | `EMPLOYEEDRILLERFINALBONUS` | production |
| `RX` | PARTICIPANTSEARN | Equipping bonus | `EMPLOYEEEEQUIPPINGBONUS` | production |
| `71`, `71C` | PARTICIPANTSEARN | Safety bonus | `EMPLOYEESAFETYBONUS` | safety |
| `DR` | MINERSEARN | Stope miners | `CONTRACTORBONUS` | excluded (miners) |
| `71A`, `71B` | MINERSEARN | Miners' safety | `EMPLOYEESAFETYBONUS` | excluded (miners) |
| `KA` | MINERSEARN | Stores bonus | `STORESBONUS` | excluded (miners) |
| `RX` | MINERSEARN | Equipping miners | `EQUIPPERBONUSTOPAY` | excluded (miners) |

Payroll matches the calc per employee for every code (e.g. 202608: all eight groups exact;
`scripts/verify_payroll_vs_calc.py`).

Row kinds for a period P: **gross** (positive sends), **correction** (negative rows not on a `RECOVERY%` gang,
some on gang `Dummy`), **recovery** (`GANG LIKE 'RECOVERY%'`, I-Recover withholding of an earlier overpayment,
max 50%). **Earned bonus for P = gross + correction**; recoveries are shown apart. Dummy corrections and recoveries
take the gang of the same employee's gross send (same section + code first), else their latest earlier gang.

## Gang type

`GANGLINKEARN<P>` (one type per gang) → `PARTICIPANTSEARN<P>.GANGTYPE` (`'0'` = not a home row) → `GANGLINK` for P →
nearest month in `GANGLINK`. Gang codes are upper-cased. Coverage: every participant payment maps to a stope team
type (excluded "other" = R0.00 in 202511–202610).

Gang types: STOPE BREAKING, STOPE CLEANING, CENTRE GULLY, MONOWINCH, EQUIPPING. All five are in scope.
Payroll section `S_AVG` = the section-average equipping crews (gangs `JCUV…`, `JCM…`): no workplaces or m² of their own,
crew `'0'` in the gang-link table, paid 70% of the panels' average.

## Actual m² (survey)

`PRODUCTIONEARN<P>` repeats some workplaces (rows per on-reef split) → per workplace take
`MAX(WORKPLACETOTALSTOPESQM) + MAX(WORKPLACETOTALLEDGESQM) + MAX(WORKPLACEEXTRAM2)`: the survey m² before the
stoping-width factor, including authorised reef-reclamation / trench units (m³ paid as m², Note for the Record
18 March 2025). Before 202108 these columns do not exist and `WORKPLACETOTALSQM` is used (no factors then).

`WORKPLACETOTALSQM` from 202108 is **after** the stoping-width factor (e.g. 276 m² × 1.2 = 331.2) — it is the bonus
system's m², not the actual m², so it is not used for Actual m².

Gang m² = the actual m² of the workplaces the gang is linked to (`GANGLINKEARN<P>` gang × workplace). Breaking gangs'
m² add up to the section m² except when a workplace is shared by two breaking gangs.

**Not available at Joel: planned (call) m².** The scheme has no production call; the bonus is looked up in
Appendix I / II from the crew's m² per person (`CREWTOTALSQMADJUSTED` ÷ `CREWLABOUR`). So Planned m², Achievement,
Performance (Gang Detail) and the "Planned m² from the system" forecast target show n/a with an ⓘ; Crew Performance
and Best vs Worst rank on m² and m² per man instead.

## Calc engine (participants, home rows)

Per person (verified on every record of every period 202111+, `scripts/verify_components.py`):

- `EMPLOYEESTOPINGBONUS` = crew base (`CREWSTOPINGBONUS`: table value × mining factors, net of the sweepings and
  routine-visit penalties) × shifts worked ÷ `MONTHSHIFTS` × `EMPLOYEEFACTOR` (= participation share × appointment factor).
- `EMPLOYEEPRODUCTIONBONUS` = `EMPLOYEESTOPINGBONUS` × `EMPLOYEESAFETYREPRATE` (1.1 for safety reps).
- KA (not equipping) = production + `EMPLOYEEAWOPPENALTY` + `EMPLOYEEPENALTY`.
- RX: equipping crews linked to a panel = production + AWOP + penalty; section-average equipping (S_AVG) =
  `EQUIPPINGPRODUCTIONBONUS` + `EQUIPPINGAWOPPENALTY` + `EQUIPPINGPENALTY`.
- Safety = `EMPLOYEEPRESAFETYBONUS` + `EMPLOYEESAFETYAWOPPENALTY` (S_AVG: the `EQUIPPING*` columns). Pre-safety =
  25% of `CREWFULLSTOPINGBONUS` (the table value before mining factors) × shifts ÷ month shifts × `EMPLOYEEFACTOR` × rep.
- `EMPLOYEESWEEPINGPENALTY` / `EMPLOYEEMMPENALTY` are the penalties already taken out of `EMPLOYEESTOPINGBONUS`.

Dashboard component split (adds up to KA + RX + BF exactly): **Stoping (base)** = production − sweepings penalty −
routine-visit penalty − driller − AWOP − penalty; plus **Sweepings penalty**, **ORM / HOD visit penalty**, **Driller
bonus**, **AWOP penalty**, **Other penalties**; **Safety** separately.

Crew-level settings in `GANGLINKEARN<P>` (from 202108): `CREWSWEEPINGSPENALTYPERCENTAGE` (0/−25/−50/−75/−100),
`CREWMMPENALTYPERCENTAGE` (routine visits), `CREWSAFETYPENALTYPERCENTAGE` (0 / −25 per dressing case / −100),
`CREWPHYSICALCONDITIONRATE` (Pivot rating, < 90 → −100% safety), `GANGLTI` (`L1` = one LTI, `D1`–`D4` = dressing
cases), `CREWRATETYPE` (stope table or drive table). Safety bonus "lost" = 25% × `CREWFULLSTOPINGBONUS` × shifts ÷
month shifts × `EMPLOYEEFACTOR` × rep × AWOP × penalty % (an estimate: the system zeroes the pre-safety columns).
In 202511–202610 the Pivot rule caused about 95% of the safety bonus lost.

Workplace factor columns: `WORKPLACESWRATE` (stoping width factor on m²), `WORKPLACESTOPEWIDTHRATE` (penalty for being
wider than planned), `WORKPLACECHANNELWIDTHRATE`, `WORKPLACELEDGERATE`, `WORKPLACESTEEPSTOPERATE` (multiplier),
`WORKPLACEWINZERATE`, `WORKPLACEDIFFICULTWINZERATE` (multiplier, default 1), `WORKPLACEDOUBLECUTRATE`,
`WORKPLACERGMFACTOR`, `WORKPLACEPILLARPENALTYPERCENTAGE`.

## Crews and labour

Crew of a gang = the crew it is linked to most often in `GANGLINKEARN<P>` (ties: the first crew name); `'0'` = none.
Labour = `GANGSHIFTS ÷ MONTHSHIFTS`, rounded (as the bonus system counts it). The bonus is pro-rated on shifts worked,
so "Eff Shifts" = `SHIFTS_WORKED`. Sick leave = days with a Harmony sick code (C, S, c, s, f, F, m, M, p, 2, 7) in
`BONUSSHIFTS`, own-section row only — **the Joel time office should confirm the code legend.**

## Compare Gangs and Crew Ranking (Gang Analysis → 5 and 6)

`/api/gang-compare` (`queries.gang_compare`), one request shared by both tabs, as in the sister dashboards: per crew
per month ("crews"), per crew × month × gang × wage code ("labour") and per crew × month × breaking-gang workplace
("workplaces"), for the selected months, all sections and stope team gang types (the tabs have their own section box).
Joel's workplaces carry no rate type (all `STP`), so the workplace type is the REV02 mining factor on the workplace
(double cut, winze, ledging, steep stope) or else the crew's table (`CREWRATETYPE`: Appendix I / II). Survey m² of the
workplaces adds up to the crew's m² in every month (checked 202511–202610); Bonus m² = `WORKPLACETOTALSQM` (after the
stoping-width factor). Crew = a stope breaking gang (its code is the crew code) plus
the cleaning, centre gully, monowinch and equipping gangs linked to it; S_AVG gangs belong to no crew. Months before
202108 have no crews in `GANGLINKEARN` and are not ranked. Per crew-month: breaking-gang survey m², `CREWLABOUR`
(breaking + cleaning, the Appendix I / II labour), payroll production + safety of all the crew's gangs, calc sweepings
penalty, safety given (before personal AWOP) vs 25% × `CREWFULLSTOPINGBONUS` pro rata (equal for every clean crew,
checked 202511–202610; ×1.2 with the RGM factor in 202601, capped at 100% on the page), "table" =
`CREWFULLSTOPINGBONUS` > 0 (m² reached the bonus table), LTI / dressing codes, Pivot < 90%, shifts / AWOP / month shifts
from the participants. The page turns each parameter into a percentage and weights it with the user's points (saved in
the browser as `joel_rk_weights`), the same scoring as the Tshepong dashboard.

## Partially paid months

A month is "still being paid" when payroll is below 90% of the calculation **and** it is one of the two newest months.
Older months below 90% (202105, 202204, 202307, 202309, 202603) were recalculated after payment and the recalculation
was never paid, so they count as complete. 202110 (payroll 6% of the calculation, 56 rows) is treated as incomplete.

## Policy vs system (`scripts/verify_policy_vs_system.py`)

| Rule | System | Impact (202511–202610) |
|---|---|---|
| Centre gully / mono winch paid "the average bonus of the panels" (7.3) | 70% share (`GANGTYPE PERCENTAGE`) | ≈ R3.4m to pay 100% |
| No driller bonus in REV02 | BF paid from the calc | R1.48m |
| Supervisor ×1.5 for centre gully and mono winch crews (11.5) | also paid in equipping crews (006M004 / 006M005) | ≈ R0.38m |
| Miner's assistant ×1.2 (11.4) | some records at ×1.3 although the table says 1.2 | small |
| Routine visits 25% / 50% / 75% | one step (−25%) | none charged |
| Not in REV02 | RGM factor ×1.2 (202601+), pillar penalty −10% (202606+) | 18 workplace-months with RGM |
| Channel width 2.21 m+ on the drive table (4.11) | 200–239 cm ×2 on the stope table | 35 workplace-months 2.21–2.39 m |
| Ledging with sub-standard support ×1.1 (6.1) | not set up | — |

Matching: stoping width factors (incl. the 100–105 cm correction), stoping width penalties, channel width factors,
ledging ×1.35, steep ×1.2, winze ×1.35 / ×1.5, double cut, drive crew ×2, sweepings penalties, AWOP −50/−100%,
safety 25% / dressing −25% per case / LTI / Pivot < 90%, team leader ×2, safety rep ×1.1, equipping 70%, miners ×4
capped at R120 000.

## Audit Pack (Excel)

The **Audit Pack** button exports, for the applied filters, every dashboard value with its source tables, columns,
a plain-language explanation and a SQL query (run after the pack's 'SQL Setup' sheet) that reproduces it. The program
runs that SQL at export and shows whether it matches (`web/audit.py`). Checked: all values match for 202511–202610,
202203–202310 (section JCAB) and 202101–202107.
