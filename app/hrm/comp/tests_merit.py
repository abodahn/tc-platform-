"""HR lane F: merit plans (rules, Excel import, exceptions, versions, hand-over to a merit cycle).

    python -m app.hrm.comp.tests_merit

Throw-away SQLite DB; made-up people, amounts and rules only.
"""
import io
import json
from decimal import Decimal

from app.hrm.comp.tests_comp import FAIL, check, clients, make_app, roster

RULES = [["flat_pct", 4], ["incentive_pct", 10], ["meal_days", 20], ["meal_old", 10], ["meal_new", 15],
         ["ot_growth_pct", 20], ["si_growth_pct", 10], ["si_growth_new_pct", 2], ["si_min", 2000], ["si_max", 9000],
         ["si_emp_pct", 11], ["si_comp_pct", 18.75], ["rating_from", 40, 50, 80, 90],
         ["loyalty", 1, 0, 10, 20, 30, 40], ["loyalty", 2, 0, 100, 200, 300, 400],
         ["behaviour", 5, 1, 2, 3, 4, 5], ["behaviour", 4, 0, 1, 2, 3, 4],
         ["points", 0, 5, 5, 5], ["points", 1, 3, 3, 3], ["points", 2, 1, 1, 1],
         ["group", 1, "Line", "matrix", "", 0], ["group", 2, "Leads", "pct", 10, 0], ["group", 3, "New", "none", "", 1]]
HEAD = ["Code", "Name", "Group", "Department", "Joining date", "Headcount", "Weight", "Warnings", "Absence", "Penalties",
        "PA %", "Rating", "Basic", "Has incentive", "Has meal", "OT average", "Insured wage", "Tax", "Transport",
        "Adjusted basic", "New basic", "Insured wage new", "Cost after"]
PEOPLE = [
    # matrix: flat 200 + 0.5 x 300 + 4% of 5000 (one absence: (3+5+5)/3 = 4.33 -> 4; rating 5 -> 4%) = 550
    ["MP-1", "Demo one", 1, "Sewing", "2020-03-10", None, 0.5, 0, 1, 0, 0.95, 5, 5000, 1, 1, 300, 4000, 50, 100, None, None, None, None],
    ["MP-2", "Demo two", 2, "Sewing", "2015-01-01", None, 1, 0, 0, 0, 0.7, 3, 4000, 1, 1, 0, 8900, 0, 100, 4500, None, None, 1],
    ["MP-3", "Demo three", 3, "Office", "2025-12-01", None, 1, 0, 0, 0, 0.7, 5, 6000, 0, 0, 100, 2500, 0, 0, None, 6000, None, None],
    ["MP-4", "=2+2", 1, "Office", "2020-01-01", None, 1, 0, 0, 0, None, 0, 3000, 0, 0, 0, 1000, 0, 0, None, 3600, 2500, None],
    ["MP-5", "Demo five", 1, "Office", "2020-01-01", None, 1, 0, 9, 9, 0.6, 3, 3000, 0, 0, 0, 0, 0, 0, None, 3333.33, None, None],
    [None, "Owners", 2, "Office", None, 4, 0, 0, 0, 0, None, 0, 40000, 0, 0, 0, 20000, 900, 0, None, None, None, None]]


def book(people=PEOPLE, rules=RULES, head=HEAD):
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Cover"
    ws.append(["Nothing here"])
    ws = wb.create_sheet("People")
    ws.append(["Company list"])
    ws.append(head)
    for r in people:
        ws.append(r)
    if people is PEOPLE:
        ws["B6"].data_type = "s"                    # a name that looks like a formula, stored as text
    if rules:
        ws = wb.create_sheet("Rules")
        for r in rules:
            ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    buf.filename = "list.xlsx"
    return buf


def test_rules():
    from app.hrm.comp import merit as M
    for a, b, want in (("2020-03-10", "2026-02-02", 6), ("2025-08-02", "2026-02-02", 1), ("2025-08-03", "2026-02-02", 0),
                       ("2024-02-29", "2026-02-28", 2), ("2024-01-31", "2024-12-31", 1), (None, "2026-02-02", 0),
                       ("2027-01-01", "2026-02-02", 0)):
        check(f"seniority {a} -> {b} = {want}", M.seniority(a, b) == want, M.seniority(a, b))
    check("whole(): half away from zero, like Excel", [M.whole(Decimal(x)) for x in ("0.5", "1.5", "2.5")] == [1, 2, 3])
    check("thousands comma yes, decimal comma no", [M.num(x) for x in ("1,234.50", "1,234,567", "٥,٠٠٠", "7,5", "5000,50", "0,5", "0,125", "1234,567", ",125",
                                                                             "1E+999999", "1E-999999")] ==
          [Decimal("1234.50"), Decimal(1234567), Decimal(5000)] + [None] * 7 + [0])
    for bad in ("NaN", "Infinity", "-1", "", "x", "101", "0.05", "7,5"):
        try:
            M.clean_rules({"flat_pct": bad})
            got = "accepted"
        except M.RuleError as e:
            got = str(e)
        check(f"rule value {bad!r} is refused by name", got == "flat_pct", got)


def run():
    app = make_app("hrmmerit_")
    with app.app_context():
        from app.db import get_db
        from app.hrm.comp import merit_plans as MP, services as C
        test_rules()
        c = get_db()
        c.execute("INSERT INTO hrm_grades (code, name_en, level, active) VALUES ('MG','Grade',1,1)")
        g = c.execute("SELECT id FROM hrm_grades WHERE code='MG'").fetchone()["id"]
        emp, uid = roster(c, {
            "MP-0": (g, "9000", None, "2020-01-01", True), "MP-1": (g, "5000", "MP-0", "2020-03-10", True),
            "MP-2": (g, "4000", "MP-0", "2015-01-01", True), "MP-3": (g, "6000", None, "2025-12-01", True),
            "MP-4": (g, "3100", None, "2020-01-01", True), "MP-5": (g, "3000", None, "2020-01-01", True)},
            {"mp.hr": ("hr_manager", "MP-5"), "mp.maker": ("hr_personnel_manager", None), "mp.pay": ("payroll_manager", None),
             "mp.adm": ("hr_admin", None), "mp.plain": ("normal_user", "MP-1"), "mp.dept": ("hr_manager", None),
             "mp.boss": ("hr_manager", None)})
        c.execute("UPDATE users SET scope_department='Sewing' WHERE username='mp.dept'")
        c.commit()
        cl = clients(app, uid)

        def U(name):
            return dict(c.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone())
        hr, form = U("mp.hr"), {"name": "Plan A", "as_of": "2026-02-02"}

        def lines(pid):
            return {r["employee_code"]: dict(r) for r in c.execute("SELECT * FROM hrm_merit_lines WHERE plan_id=?", (pid,))}

        # ---- refused files save nothing ---------------------------------------------------
        _, err, _b = MP.create_plan(hr, form, book(rules=None))
        check("first file without rules is refused", err == "hrm.comp.mp.err.no_rules", err)
        _, err, bad = MP.create_plan(hr, form, book(rules=[r for r in RULES if r[0] != "si_max"]))
        check("a missing rule is named", (err, bad) == ("hrm.comp.mp.err.rules", ["si_max"]), (err, bad))
        wrong = [list(PEOPLE[0]), list(PEOPLE[0]), ["MP-9", "X", 9] + PEOPLE[0][3:], ["MP-8", "X", 1] + PEOPLE[0][3:12] + ["abc"] + PEOPLE[0][13:],
                 ["MP-7", "X", 1] + PEOPLE[0][3:12] + [None] + PEOPLE[0][13:]]
        _, err, bad = MP.create_plan(hr, form, book(people=wrong))
        check("bad rows are listed by row and column", bad == ["4: Code", "5: Group", "6: Basic", "7: Basic"], bad)

        def one(**over):                    # the first person with some cells replaced, and a Rule + Rule value pair
            row = dict(zip(HEAD + ["Rule", "Rule value"], PEOPLE[0] + [None, None]), **over)
            return MP.create_plan(hr, form, book(people=[[row[h] for h in HEAD + ["Rule", "Rule value"]]], head=HEAD + ["Rule", "Rule value"]))
        for over, field in (({"Rule": "fixed", "Rule value": 15}, "Rule value"), ({"Rule": "pct", "Rule value": 0.15}, "Rule value"),
                            ({"Rule": "pct", "Rule value": 500}, "Rule value"), ({"Rule value": 15}, "Rule value"), ({"Rule": "double"}, "Rule"),
                            ({"PA %": 85}, "PA %"), ({"Weight": "0,5"}, "Weight"), ({"Rating": "1E+999999"}, "Rating"),
                            ({"Absence": 3000000000}, "Absence"), ({"Basic": "1E+30"}, "Basic")):
            _, err, bad = one(**over)
            check(f"file: {over} is refused at {field}", (err, bad) == ("hrm.comp.mp.err.rows", [f"3: {field}"]), (err, bad))
        _, err, bad = MP.create_plan(hr, form, book(people=[PEOPLE[0][:20] + [4000, None, None]]))
        check("file: a typed new basic below the old one is refused", bad == ["3: New basic"], (err, bad))
        _, err, bad = MP.create_plan(hr, form, book(rules=RULES[:13] + [["loyality", 2, 0, 1, 2, 3, 4]] + RULES[13:]))
        check("a Rules row that is not understood is refused, not dropped", (err, bad) == ("hrm.comp.mp.err.rules", ["14: loyality"]), (err, bad))
        for more, row in ((["flat_pct", 40], "24: flat_pct"), (["loyalty", 2, 0, 0, 0, 0, 0], "24: loyalty 2"), (["group", 1, "Line", "pct", 50, 0], "24: group 1"),
                          (["group", 4, "Other", "none", 12, 0], "24: group 4"), (["group", 4, "Other", "none", "", "maybe"], "group 4")):
            _, err, bad = MP.create_plan(hr, form, book(rules=RULES + [more]))
            check(f"Rules sheet: {more} is refused", (err, bad) == ("hrm.comp.mp.err.rules", [row]), (err, bad))
        two = book()
        import openpyxl
        wb = openpyxl.load_workbook(two)
        wb.copy_worksheet(wb["Rules"]).title = "RULES "
        two = io.BytesIO()
        wb.save(two)
        two.seek(0)
        check("two Rules sheets are refused", MP.create_plan(hr, form, two)[1:] == ("hrm.comp.mp.err.two", ["RULES "]))
        for gone, name in ((["loyalty", 3, 0, 0, 0, 0, 0], "loyalty"), (["behaviour", 5], "behaviour")):
            rules = [r for r in RULES if r[:2] != gone] if len(gone) == 2 else [r for r in RULES if r[:2] != ["loyalty", 2]] + [gone]
            _, err, bad = MP.create_plan(hr, form, book(rules=rules))
            check(f"a missing row in the {name} table is refused", (err, bad) == ("hrm.comp.mp.err.rules", [name]), (err, bad))
        for at, typed in ((20, "5900,50"), (20, "#REF!"), (21, "4500,5")):
            _, err, bad = MP.create_plan(hr, form, book(people=[PEOPLE[0][:at] + [typed] + PEOPLE[0][at + 1:]]))
            check(f"{HEAD[at]} {typed!r} is refused, not dropped", (err, bad) == ("hrm.comp.mp.err.rows", [f"3: {HEAD[at]}"]), (err, bad))
        two = book()
        wb = openpyxl.load_workbook(two)
        wb.copy_worksheet(wb["People"]).sheet_state = "hidden"
        two = io.BytesIO()
        wb.save(two)
        two.seek(0)
        check("two sheets of employees are refused", MP.create_plan(hr, form, two)[1:] == ("hrm.comp.mp.err.two", ["People Copy"]))
        check("a repeated column is refused", MP.create_plan(hr, form, book(people=[PEOPLE[0] + [1]], head=HEAD + ["Basic"]))[1] == "hrm.comp.mp.err.two")
        for gone, typed in (("Joining date", "Join date"), ("Absence", "Absences"), ("OT average", None)):
            _, err, bad = MP.create_plan(hr, form, book(head=[typed if h == gone else h for h in HEAD]))
            check(f"a list without the column {gone} is refused, not read as zeros", (err, bad) == ("hrm.comp.mp.err.columns", [gone]), (err, bad))
        _, err, _b = MP.create_plan(hr, form, io.BytesIO(b"%PDF-1.4 nothing"))
        check("not a workbook -> form error", err in ("hrm.comp.mp.err.file", "hrm.comp.mp.err.header"), err)
        _, err, _b = MP.create_plan(hr, dict(form, as_of="soon"), book())
        check("a wrong date is refused", err == "hrm.comp.err.date", err)
        check("nothing was saved", not c.execute("SELECT COUNT(*) AS n FROM hrm_merit_plans").fetchone()["n"])

        # ---- the calculation --------------------------------------------------------------
        pid, err, bad = MP.create_plan(hr, form, book())
        check("plan created", pid and not err, (err, bad))
        L = lines(pid)
        a = L["MP-1"]
        check("matrix raise = flat + weight x loyalty + behaviour", (a["flat"], a["loyalty"], a["behaviour"], a["new_basic"], a["raise_pct"])
              == ("200", "200.00", "200", "5600.00", "12.00"), {f: a[f] for f in ("flat", "loyalty", "behaviour", "new_basic", "discipline", "seniority")})
        p = MP.detail(hr, pid)
        cost = MP.line(hr, a["id"])["costs"]
        check("cost parts before / after", {k: (int(x), int(y)) for k, (x, y) in cost.items() if k != "tax"} == {
            "basic": (5000, 5600), "special": (0, 0), "incentive": (500, 560), "meal": (200, 300), "ot": (300, 360),
            "si": (1190, 1309), "transport": (100, 100)}, cost)
        from app.hrm.payroll_engine.tax import grossed_up_breakdown
        check("tax is grossed up on the new net pay", Decimal(a["tax_new"]) == grossed_up_breakdown(Decimal("6820"))["monthly_tax"], a["tax_new"])
        check("cost after = sum of its parts", Decimal(a["ctc_new"]) == sum(y for _x, y in cost.values()), a["ctc_new"])
        b = L["MP-2"]
        check("percentage group; agreed pay above it is a special incentive, not basic", (b["new_basic"], b["special"]) == ("4400.00", "100.00"), (b["new_basic"], b["special"]))
        check("insured wage stops at the ceiling", b["insured_new"] == "9000.00", b["insured_new"])
        check("no raise + the new joiners' insured growth", (L["MP-3"]["new_basic"], L["MP-3"]["insured_new"]) == ("6000.00", "2550.00"), L["MP-3"]["insured_new"])
        check("overtime of new joiners does not grow", str(MP.line(hr, L["MP-3"]["id"])["costs"]["ot"][1]) == "100.00")
        check("a basic typed in the file is kept as a visible decision (20% -> pct)", (L["MP-4"]["rule"], L["MP-4"]["rule_value"], L["MP-4"]["new_basic"])
              == ("pct", "20", "3600.00"), L["MP-4"]["rule_value"])
        check("a typed insured wage is kept", L["MP-4"]["insured_new"] == "2500.00", L["MP-4"]["insured_new"])
        check("an uneven typed basic is a fixed amount", (L["MP-5"]["rule"], L["MP-5"]["new_basic"]) == ("fixed", "3333.33"), L["MP-5"]["rule"])
        check("too many incidents score 0", L["MP-5"]["discipline"] == 2, L["MP-5"]["discipline"])
        t = L[None]
        check("a group total: insured limits and tax apply per head", (t["insured_new"], Decimal(t["tax_new"])) ==
              ("22000.00", grossed_up_breakdown(Decimal("11000"))["monthly_tax"] * 4), (t["insured_new"], t["tax_new"]))
        S = p["summary"]
        check("totals: people, basic, whole cost", (S["people"], S["comp"]["basic"][:2]) == (9, ["61000.00", "66933.33"]) and
              Decimal(S["comp"]["total"][1]) == sum(Decimal(x["ctc_new"]) for x in L.values()), (S["people"], S["comp"]["basic"]))
        check("file comparison counts who differs", S["comp"]["total"][3:] == [1, 1] and S["comp"]["basic"][3:] == [3, 0], S["comp"])
        check("things to check are counted", S["marks"] == {"exceptions": 2, "special": 1, "rating_band": 1, "no_insured": 1, "groups": 1}, S["marks"])
        check("filters: exceptions / group / search", [len(MP.detail(hr, pid, **q)["lines"]) for q in
              ({"show": "exceptions"}, {"group": "2"}, {"q": "demo t"}, {"q": "MP-3", "show": "exceptions"})] == [2, 2, 2, 0])

        from app.hrm.comp.merit_plans import _order
        check("years of service are listed in order", [x[0] for x in sorted({"12–14": 0, "3–5": 0, "15+": 0, "0–2": 0}.items(), key=_order)] ==
              ["0–2", "3–5", "12–14", "15+"])

        for over, mark in (({"Joining date": None}, "no_joined"), ({"Joining date": "2062-03-10"}, "no_joined"), ({"Has meal": "yes", "Has incentive": "No"}, None)):
            tmp, err, _b = one(**over)
            ln = MP.line(hr, lines(tmp)["MP-1"]["id"])
            check(f"file: {over} is " + ("marked to check" if mark else "read as yes and no"), ("no_joined" in ln["flags"]) == bool(mark) and
                  (mark or (ln["has_meal"], ln["has_incentive"]) == (1, 0)), (err, ln["flags"]))
            MP.delete_plan(hr, tmp)
        c.execute("UPDATE prob_employees SET employment_status='exited' WHERE employee_code='MP-1'")
        c.commit()
        tmp = one()[0]
        check("somebody who left is marked to check", "unlinked" in MP.line(hr, lines(tmp)["MP-1"]["id"])["flags"])
        MP.delete_plan(hr, tmp)
        c.execute("UPDATE prob_employees SET employment_status='active' WHERE employee_code='MP-1'")
        c.commit()

        # ---- decisions + rules --------------------------------------------------------------
        def edit(user, code, **f):
            f = dict({"rating": "3", "rule": "", "rule_value": "", "adjusted_basic": "", "note": ""}, **f)
            return MP.save_line(user, L[code]["id"], f)[1]
        check("own line cannot be changed", edit(hr, "MP-5", rating="5") == "hrm.comp.err.self_edit")
        check("an exception needs a reason", edit(hr, "MP-1", rule="pct", rule_value="15") == "hrm.comp.err.reason")
        check("a basic is never lowered", edit(hr, "MP-1", rule="fixed", rule_value="4999", note="x") == "hrm.comp.mp.err.below")
        check("NaN / out of range are form errors", [edit(hr, "MP-1", rule="pct", rule_value=v, note="x") for v in ("NaN", "101", "")] == ["hrm.comp.err.pct"] * 3
              and edit(hr, "MP-1", rating="6") == "hrm.comp.mp.err.rating" and edit(hr, "MP-1", adjusted_basic="x") == "hrm.comp.err.amount")
        check("view-only role cannot edit", edit(U("mp.pay"), "MP-1") == "hrm.comp.err.forbidden")
        check("an exception is applied", edit(hr, "MP-1", rule="pct", rule_value="15", note="promotion") is None and lines(pid)["MP-1"]["new_basic"] == "5750.00")
        check("the plan's totals follow", MP.detail(hr, pid)["summary"]["comp"]["basic"][1] == "67083.33")
        old = MP.line(hr, L["MP-1"]["id"])["stamp"]
        check("a save from the page as it is now works", edit(hr, "MP-1", rule="pct", rule_value="15", note="promoted", seen=old) is None)
        check("a save from an older page is refused", edit(hr, "MP-1", rating="1", seen=old) == "hrm.comp.mp.err.changed" and
              lines(pid)["MP-1"]["new_basic"] == "5750.00")
        cp, err = MP.copy_plan(hr, pid)
        check("copy keeps people and decisions", err is None and lines(cp)["MP-1"]["new_basic"] == "5750.00")
        rules = MP.detail(hr, cp)["rules"]

        def rform(**over):
            f = {k: v for k, v in rules.items() if isinstance(v, str)}
            for key, tag in (("loyalty", "loy"), ("behaviour", "beh"), ("points", "pts")):
                f.update({f"{tag}_{r}_{i}": x for r, v in rules[key].items() for i, x in enumerate(v)})
            for no, gr in rules["groups"].items():
                f.update({f"g_{no}_rule": gr["rule"], f"g_{no}_value": gr["value"] or "", f"g_{no}_new": str(gr["newcomer"])})
            return dict(f, **over)
        check("saving the same rules changes nothing", MP.save_rules(hr, cp, rform()) == (None, []) and
              {k: v["ctc_new"] for k, v in lines(cp).items()} == {k: v["ctc_new"] for k, v in lines(pid).items()})
        check("rules saved from an older page are refused", MP.save_rules(hr, cp, rform(seen="old"))[0] == "hrm.comp.mp.err.changed" and
              MP.save_rules(hr, cp, rform(seen=MP.detail(hr, cp)["stamp"])) == (None, []))
        check("a wrong rule is refused and named", MP.save_rules(hr, cp, rform(loy_1_2="x")) == ("hrm.comp.mp.err.rules", ["loyalty 1"]))
        check("new rules recalculate the copy only", MP.save_rules(hr, cp, rform(g_2_value="20")) == (None, []) and
              (lines(cp)["MP-2"]["new_basic"], lines(pid)["MP-2"]["new_basic"], lines(cp)["MP-1"]["new_basic"]) == ("4800.00", "4400.00", "5750.00"))
        check("line ids survive a recalculation", {r["id"] for r in lines(cp).values()} == {r["id"] for r in MP.detail(hr, cp)["lines"]})

        # ---- export reads back ---------------------------------------------------------------
        name, xlsx = MP.export(hr, pid)
        cells = [v for row in openpyxl.load_workbook(io.BytesIO(xlsx))["Employees"].iter_rows(values_only=True) for v in row]
        check("export: a name that looks like a formula is text", "'=2+2" in cells and "=2+2" not in cells)
        back, err, bad = MP.create_plan(hr, dict(form, name="Plan B"), io.BytesIO(xlsx))
        same = ("rule", "rule_value", "new_basic", "special", "insured_new", "tax_new", "ctc_old", "ctc_new")
        check("an exported plan uploads to the same result", back and {k: [v[f] for f in same] for k, v in lines(back).items()} ==
              {k: [v[f] for f in same] for k, v in lines(pid).items()}, (err, bad))
        check("... and nobody differs from the file", MP.detail(hr, back)["summary"]["comp"]["total"][4] == 0)

        wb = openpyxl.load_workbook(io.BytesIO(xlsx))
        ws, col = wb["Employees"], {h: i for i, (h, _f) in enumerate(MP.INPUTS + MP.RESULTS, start=1)}
        at = {r[0].value: r[0].row for r in ws.iter_rows(min_row=2)}
        ws.cell(at["MP-1"], col["Rule"]).value = ws.cell(at["MP-1"], col["Rule value"]).value = None
        ws.cell(at["MP-1"], col["Rating"]).value = 1
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        ed, err, bad = MP.create_plan(hr, dict(form, name="Plan C"), buf)
        check("an exported plan that was edited is calculated again, the old result is not kept", ed and
              (lines(ed)["MP-1"]["new_basic"], lines(ed)["MP-1"]["rule"]) == ("5200.00", None), (err, bad, ed and lines(ed)["MP-1"]["new_basic"]))
        MP.delete_plan(hr, ed)
        MP.save_line(hr, L["MP-3"]["id"], {"rating": "5", "note": "one\x0btwo"})
        check("a control character in a note does not break the export", MP.export(hr, pid) is not None)

        wb = openpyxl.load_workbook(book(rules=[["flat_pct", 20]] + RULES[1:]))
        wb["Rules"].title = "Rules 2027"
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        ed, err, bad = MP.create_plan(hr, dict(form, name="Plan D"), buf)
        check("a rules sheet with another name is read, not replaced by the last plan's rules", ed and MP.detail(hr, ed)["rules"]["flat_pct"] == "20", (err, bad))
        MP.delete_plan(hr, ed)

        # ---- hand-over to a merit cycle --------------------------------------------------------
        cid, err = C.create_cycle(hr, {"name": "Merit", "effective_from": "2027-01-01"})
        C.generate_population(hr, cid)
        prop = lambda: {r["employee_code"]: dict(r) for r in c.execute(                      # noqa: E731
            "SELECT p.*, e.employee_code FROM hrm_comp_proposals p JOIN prob_employees e ON e.id=p.employee_id WHERE cycle_id=?", (cid,))}
        check("cycle must be draft or open", MP.send(hr, pid, 0)[1] == "hrm.comp.err.not_found")
        n, err = MP.send(hr, pid, cid)
        check("send: counts", (err, {k: n[k] for k in ("sent", "same", "kept", "basic", "own", "absent")} if n else None) ==
              (None, {"sent": 2, "same": 1, "kept": 0, "basic": 1, "own": 1, "absent": 0}), (err, n))
        P = prop()
        check("send: exact new basic + its %", (P["MP-1"]["proposed_basic"], P["MP-1"]["proposed_pct"], P["MP-2"]["proposed_basic"]) == ("5750.00", "15.00", "4400.00"),
              P["MP-1"])
        check("send: own line, mismatched basic and people without a raise stay empty", not any(P[x]["proposed_pct"] for x in ("MP-0", "MP-3", "MP-4", "MP-5")))
        check("no salary changed", c.execute("SELECT COUNT(*) AS n FROM hrm_salaries WHERE valid_from>'2026-01-01'").fetchone()["n"] == 0)
        c.execute("UPDATE hrm_comp_proposals SET rationale='No raise this year' WHERE id=?", (P["MP-3"]["id"],))
        c.commit()
        MP.save_line(hr, L["MP-3"]["id"], {"rating": "5", "rule": "pct", "rule_value": "5", "note": "x"})
        n, err = MP.send(hr, pid, cid)
        check("a manager's written 'no raise' stays", (n["sent"], n["kept"]) == (2, 1) and prop()["MP-3"]["rationale"] == "No raise this year", n)
        n, err = MP.send(U("mp.boss"), pid, cid)
        check("the raise of whoever uploaded the list is not sent by a colleague either", n["own"] == 1 and not prop()["MP-5"]["proposed_pct"], n)
        MP.save_line(hr, L["MP-1"]["id"], {"rating": "3", "rule": "none", "note": "left out"})
        n, err = MP.send(hr, pid, cid)
        P1 = prop()["MP-1"]
        check("a raise the plan no longer gives is taken out of the cycle", n["cleared"] == 1 and
              (P1["proposed_pct"], P1["proposed_basic"], P1["rationale"]) == (None, None, None), (n, P1))
        MP.save_line(hr, L["MP-1"]["id"], {"rating": "3", "rule": "fixed", "rule_value": "5632.33", "note": "agreed"})
        MP.send(hr, pid, cid)
        c.execute("UPDATE prob_employees SET is_deleted=1 WHERE employee_code='MP-4'")
        c.commit()
        n, err = MP.send(hr, pid, cid)
        check("people missing from the employee list are counted", n["absent"] == 1, n)
        c.execute("UPDATE prob_employees SET is_deleted=0 WHERE employee_code='MP-4'")
        c.commit()
        C.open_cycle(hr, cid)
        P1 = prop()["MP-1"]
        C.save_proposal(hr, P1["id"], {"proposed_pct": P1["proposed_pct"], "rationale": P1["rationale"]})
        check("saving a proposal without a change keeps the plan's exact basic", prop()["MP-1"]["proposed_basic"] == "5632.33", prop()["MP-1"])
        err = C.save_proposal(hr, P["MP-2"]["id"], {"proposed_pct": "7", "rationale": P["MP-2"]["rationale"]})[1]
        n, err = MP.send(hr, cp, cid)
        P = prop()
        check("sending another version keeps what a person changed since", err is None and (n["sent"], n["kept"]) == (1, 2) and P["MP-2"]["proposed_pct"] == "7.00", (err, n))
        check("a sent plan cannot be deleted", MP.delete_plan(hr, pid) == "hrm.comp.mp.err.sent")
        check("another one can", MP.delete_plan(hr, back) is None and not lines(back))

        # ---- a second cycle: what people decided there stays, what the plan took back goes --------
        first = cid
        cid, err = C.create_cycle(hr, {"name": "Merit 2", "effective_from": "2027-02-01"})
        C.generate_population(hr, cid)
        C.open_cycle(hr, cid)
        boss = U("mp.boss")

        def put(code, **cells):
            c.execute(f"UPDATE hrm_comp_proposals SET {', '.join(k + '=?' for k in cells)} WHERE id=?", [*cells.values(), prop()[code]["id"]])
            c.commit()
        n, err = MP.send(boss, pid, cid)
        check("a raise the plan already put in another cycle is not given twice", n["twice"] == 2 and not any(prop()[x]["proposed_pct"] for x in ("MP-1", "MP-2")), (n, err))
        C.cancel_cycle(hr, first, "started again")
        c.execute("INSERT INTO hrm_er_cases (ref, case_type, employee_id, status, outcome_code, hold_until) SELECT 'H-1', 'x', id, 'closed', 'increment_postponed', '2099-01-01' "
                  "FROM prob_employees WHERE employee_code='MP-1'")
        c.execute("INSERT INTO hrm_er_cases (ref, case_type, employee_id, status, outcome_code, hold_until) SELECT 'H-2', 'x', id, 'closed', 'bonus_withheld', '2099-01-01' "
                  "FROM prob_employees WHERE employee_code='MP-2'")
        c.commit()
        n, err = MP.send(boss, pid, cid)
        check("a raise postponed by a disciplinary decision is not filled in; a withheld bonus does not stop it", n["hold"] == 1 and not prop()["MP-1"]["proposed_pct"]
              and prop()["MP-2"]["proposed_pct"], (n, err))
        c.execute("UPDATE hrm_er_cases SET hold_until='2027-01-31' WHERE ref='H-1'")
        c.commit()
        n, err = MP.send(boss, pid, cid)
        check("one that ended before the raise starts does not stop it", n["hold"] == 0 and prop()["MP-1"]["proposed_pct"], (n, err))
        P = prop()
        C.save_proposal(hr, P["MP-1"]["id"], {"proposed_pct": "", "rationale": ""})
        C.save_proposal(hr, P["MP-2"]["id"], {"proposed_pct": P["MP-2"]["proposed_pct"], "rationale": P["MP-2"]["rationale"], "change_reason": "promotion"})
        put("MP-3", submitted_at="2026-12-01")
        MP.save_line(hr, L["MP-3"]["id"], {"rating": "5", "rule": "pct", "rule_value": "9", "note": "x"})
        put("MP-4", current_basic="3000")
        c.execute("UPDATE hrm_salaries SET amount='3000' WHERE component='basic' AND employee_id=(SELECT id FROM prob_employees WHERE employee_code='MP-4')")
        c.commit()
        MP.save_line(hr, L["MP-4"]["id"], {"rating": "3", "rule": "fixed", "rule_value": "3600", "note": "agreed"})
        put("MP-5", proposed_pct="50.00", proposed_basic="4500.00", rationale="MRT-00001: 50.00%")
        put("MP-0", proposed_pct="8.00", proposed_basic="9720.00", rationale="MRT-00077: 8.00%")
        c.execute("UPDATE users SET is_active=0 WHERE username='mp.hr'")
        c.commit()
        n, err = MP.send(boss, pid, cid)
        c.execute("UPDATE users SET is_active=1 WHERE username='mp.hr'")
        c.commit()
        Q = prop()
        check("a raise a person removed is not put back", Q["MP-1"]["proposed_pct"] is None, Q["MP-1"])
        check("a changed reason and a handed-in proposal stay", (Q["MP-2"]["change_reason"], Q["MP-3"]["proposed_pct"], n["kept"]) == ("promotion", "5.00", 3), (n, err))
        check("the uploader's own old raise goes and no new one comes, even with the account switched off", (n["own"], n["cleared"], Q["MP-5"]["proposed_pct"]) == (1, 1, None), n)
        check("a raise left by another plan is counted, not touched", n["other"] == 1 and Q["MP-0"]["proposed_pct"] == "8.00", n)
        check("the rest is filled", n["sent"] == 1 and Q["MP-4"]["proposed_basic"] == "3600.00", n)
        c.execute("UPDATE hrm_salaries SET amount='3100' WHERE component='basic' AND employee_id=(SELECT id FROM prob_employees WHERE employee_code='MP-4')")
        c.commit()
        n, err = MP.send(boss, pid, cid)
        check("the salary on record changed and the cycle still shows the old one: no raise on top", (n["basic"], n["cleared"], prop()["MP-4"]["proposed_basic"]) == (1, 1, None), (n, err))
        put("MP-4", proposed_pct="20.00", proposed_basic="3600.00", rationale="MRT-00001: 20.00%", change_reason="annual_review")
        C.refresh_snapshots(hr, cid)                    # MP-4 is on 3100: 20% of that is not the 3600 the plan fixed
        C.set_proposal_status(hr, P["MP-2"]["id"], True, "leaves")
        n, err = MP.send(boss, pid, cid)
        check("a fixed new basic is taken back when the salary changed", (n["basic"], n["cleared"], prop()["MP-4"]["proposed_basic"]) == (1, 1, None), (n, err))
        put("MP-4", proposed_pct="16.13", proposed_basic="3600.00", rationale="MRT-00001: 16.13%")
        check("... also when the plan's own % is the same", MP.send(boss, pid, cid)[0]["cleared"] == 1 and prop()["MP-4"]["proposed_basic"] is None)
        check("people HR left out are counted apart", (n["out"], n["absent"]) == (1, 0), n)
        late, err, bad = MP.create_plan(boss, form, book(people=[["MP-9"] + PEOPLE[0][1:]]))
        roster(c, {"MP-9": (g, "5000", None, "2020-03-10", True)}, {"mp.late": ("hr_manager", "MP-9")})
        own = lines(late)["MP-9"]
        check("your own line is locked even if your employee record came after the upload", own["employee_id"] is None and MP.line(U("mp.late"), own["id"])["mine"] and
              MP.save_line(U("mp.late"), own["id"], {"rating": "5", "rule": "pct", "rule_value": "90", "note": "me"})[1] == "hrm.comp.err.self_edit")
        MP.delete_plan(boss, late)

        # ---- once the raises are applied, the plan is their record ---------------------------------
        MP.send(boss, pid, cid)
        ref = MP.detail(hr, pid)["ref"]
        put("MP-3", proposed_pct="9.00", rationale=ref + ": 9.00%", status="applied")
        put("MP-1", proposed_pct="12.65", rationale=ref + ": 12.65%", status="open", change_reason="annual_review")
        c.execute("UPDATE hrm_comp_cycles SET status='applied' WHERE id=?", (cid,))
        c.commit()
        third = C.create_cycle(hr, {"name": "Merit 3", "effective_from": "2027-03-01"})[0]
        C.generate_population(hr, third)
        C.open_cycle(hr, third)
        n, err = MP.send(boss, pid, third)
        got = {r["employee_code"]: r["proposed_pct"] for r in c.execute("SELECT e.employee_code, p.proposed_pct FROM hrm_comp_proposals p JOIN prob_employees e "
                                                                        "ON e.id=p.employee_id WHERE p.cycle_id=?", (third,))}
        check("paid from the plan: not again in another cycle; left unpaid by an applied cycle: free for the next one", got["MP-1"] and got["MP-3"] is None and n["twice"] == 1, (n, err, got))
        C.cancel_cycle(hr, third, "test")
        was = MP.detail(hr, pid)["summary"]["comp"]
        got = [MP.save_rules(hr, pid, {})[0], MP.save_line(hr, L["MP-3"]["id"], {"rating": "5"})[1], MP.take_ratings(hr, pid, {})]
        new, err = MP.copy_plan(hr, pid)
        check("a plan whose raises were applied stays as it is; a copy can be changed", got == ["hrm.comp.mp.err.paid"] * 3 and MP.detail(hr, pid)["summary"]["comp"] == was and
              MP.save_line(hr, lines(new)["MP-3"]["id"], {"rating": "5"})[1] is None, (got, err))
        MP.delete_plan(hr, new)
        c.execute("UPDATE hrm_comp_cycles SET status='open' WHERE id=?", (cid,))
        put("MP-3", status="open")

        # ---- ratings from an appraisal cycle -------------------------------------------------------
        def cycle(ref, status, scale, reviews):
            i = c.execute("INSERT INTO hrm_appr_cycles (ref, name, status, scale_json) VALUES (?,?,?,?)", (ref, "Year", status, json.dumps(
                [{"v": v, "en": str(v)} for v in range(1, scale + 1)]))).lastrowid
            for code, (st, score, final) in reviews.items():
                c.execute("INSERT INTO hrm_appr_reviews (cycle_id, employee_id, status, score, final_rating) VALUES (?,?,?,?,?)",
                          (i, emp[code], st, score, final))
            c.commit()
            return i
        year = cycle("APC-1", "open", 5, {"MP-1": ("completed", "4.25", 4), "MP-2": ("calibration", "3.95", None), "MP-3": ("manager_review", None, None),
                                          "MP-5": ("completed", "5.00", 5)})
        four, draft = cycle("APC-2", "open", 4, {"MP-1": ("completed", "4.00", 4)}), cycle("APC-3", "draft", 5, {})
        rp, _e = MP.copy_plan(boss, pid)
        MP.save_line(boss, lines(rp)["MP-1"]["id"], {"rating": "5", "rule": "", "rule_value": "", "adjusted_basic": "", "note": ""})
        check("only launched cycles on the 1-5 scale are offered", [x["id"] for x in MP.detail(hr, rp)["appraisals"]] == [year])
        check("another scale, a draft or nothing chosen is refused", {MP.take_ratings(hr, rp, {"appraisal_id": str(x)}) for x in (four, draft, "")} ==
              {"hrm.comp.mp.err.appraisal"})
        was = lines(rp)
        check("who may not edit plans, or not see appraisals, may not take them", [MP.take_ratings(U(x), rp, {"appraisal_id": str(year)}) for x in
              ("mp.pay", "mp.dept", "mp.plain")] == ["hrm.comp.err.forbidden"] * 3 and lines(rp) == was)
        err = MP.take_ratings(hr, rp, {"appraisal_id": str(year)})
        now, got = lines(rp), MP.detail(hr, rp)["rated"]
        # rating 5 -> 4 on MP-1: the matrix pays 3% instead of 4% of 5000: 550 - 50
        check("HR's signed rating and the score go in, and the raise follows", err is None and (now["MP-1"]["pa_pct"], now["MP-1"]["rating"], now["MP-1"]["new_basic"])
              == ("0.85", 4, "5500.00"), (err, now["MP-1"]["pa_pct"], now["MP-1"]["rating"], now["MP-1"]["new_basic"]))
        check("not signed, no result, own line: untouched and counted", all(now[x] == dict(was[x], id=now[x]["id"]) for x in ("MP-2", "MP-3", "MP-4", "MP-5")) and
              [got[x] for x in MP.RATED] == [1, 0, 1, 2, 1], got)
        MP.take_ratings(hr, rp, {"appraisal_id": str(year), "unsigned": "1"})
        now, got = lines(rp), MP.detail(hr, rp)["rated"]
        check("not signed, asked for: 3.95 of 5 = 79% is a 3 by the plan's bands, not a rounded 4", (now["MP-2"]["pa_pct"], now["MP-2"]["rating"]) == ("0.79", 3) and
              [got[x] for x in MP.RATED] == [1, 1, 0, 2, 1], (now["MP-2"]["pa_pct"], now["MP-2"]["rating"], got))
        check("the unsigned ones can be listed", [x["employee_code"] for x in MP.detail(hr, rp, show="unsigned")["lines"]] == ["MP-2"])
        # view-only roles that may not open appraisals: no rating, no %, on the page or in the file
        def seen(who, code):
            ln = MP.line(U(who), lines(rp)[code]["id"])
            return ln["pa_pct"], ln["rating"], ln["loyalty"] is None, "rating" in MP.detail(U(who), rp)["summary"]["cuts"]
        check("ratings from appraisals stay hidden from who may not open appraisals", seen("mp.pay", "MP-1") == (None, None, True, False) and
              seen("mp.boss", "MP-1") == ("0.85", 4, False, True), (seen("mp.pay", "MP-1"), seen("mp.boss", "MP-1")))
        r = cl["mp.pay"].get(f"/hr/comp/plans/line/{lines(rp)['MP-1']['id']}")
        check("... and the page of one person still opens for them", r.status_code == 200 and "hrm.comp.mp.t.loyalty" in r.get_data(as_text=True), r.status_code)
        page = lambda un: cl[un].get(f"/hr/comp/plans/{rp}").get_data(as_text=True)
        check("... nor can the rule tables turn an amount back into a rating", 'name="loy_' not in page("mp.pay") and 'name="pts_' in page("mp.pay") and
              'name="loy_' in page("mp.hr"))
        x = MP.export(U("mp.pay"), rp)
        if x:
            check("... nor those in the file", not {"loyalty", "behaviour"} & {r[0] for r in openpyxl.load_workbook(io.BytesIO(x[1]))["Rules"].iter_rows(values_only=True)})
            ws = list(openpyxl.load_workbook(io.BytesIO(x[1]))["Employees"].iter_rows(values_only=True))
            check("... and are not in their export", {(r[ws[0].index("PA %")], r[ws[0].index("Rating")]) for r in ws[1:]} <= {(None, None), ("", "")} and
                  "rating" not in [r[0] for r in openpyxl.load_workbook(io.BytesIO(x[1]))["Summary"].iter_rows(values_only=True) if r])
        err = MP.take_ratings(hr, rp, {"appraisal_id": str(year)})
        now2, got = lines(rp), MP.detail(hr, rp)["rated"]
        check("taken again without the unsigned ones: the line is again what it was before", err is None and now2["MP-2"] == was["MP-2"] and
              (now2["MP-2"]["pa_pct"], now2["MP-2"]["rating"]) == ("0.7", 3) and got["waiting"] == 1, (err, now2["MP-2"]["pa_pct"], now2["MP-2"]["rating"]))
        for _twice in range(2):
            MP.take_ratings(hr, rp, {"appraisal_id": str(year), "unsigned": "1"})
        MP.take_ratings(hr, rp, {"appraisal_id": str(year)})
        check("... also after it was taken twice", lines(rp)["MP-2"] == was["MP-2"])
        same = {"rating": "3", "rule": "", "rule_value": "", "adjusted_basic": "", "note": "agreed"}
        MP.take_ratings(hr, rp, {"appraisal_id": str(year), "unsigned": "1"})
        MP.save_line(boss, lines(rp)["MP-2"]["id"], same)
        MP.take_ratings(hr, rp, {"appraisal_id": str(year)})
        check("a note alone does not sign it: the score still goes, the note stays", [lines(rp)["MP-2"][x] for x in ("pa_pct", "rating", "note", "unsigned_json")] ==
              ["0.7", 3, "agreed", None], lines(rp)["MP-2"])
        MP.take_ratings(hr, rp, {"appraisal_id": str(year), "unsigned": "1"})
        MP.save_line(boss, lines(rp)["MP-2"]["id"], {"rating": "4", "rule": "", "rule_value": "", "adjusted_basic": "", "note": ""})
        check("a rating HR types is no longer an unsigned one, and the unsigned % goes", (lines(rp)["MP-2"]["unsigned_json"], lines(rp)["MP-2"]["pa_pct"]) == (None, "0.7"))
        c.execute("UPDATE hrm_merit_lines SET pa_pct='0.95', rating=5, unsigned_json='{\"pa\": \"0.7\", \"rating\": 3}' WHERE id=?", (lines(rp)["MP-2"]["id"],))
        c.commit()
        MP.save_line(boss, lines(rp)["MP-2"]["id"], same)
        check("... also when it is the old rating", (lines(rp)["MP-2"]["pa_pct"], lines(rp)["MP-2"]["unsigned_json"]) == ("0.7", None))
        c.execute("UPDATE hrm_merit_lines SET basic='0' WHERE plan_id=? AND employee_code='MP-1'", (rp,))
        c.commit()
        was = lines(rp)["MP-1"]
        MP.take_ratings(hr, rp, {"appraisal_id": str(year), "unsigned": "1"})
        check("a name listed without pay gets no new basic from a rating", lines(rp)["MP-1"] == was)
        c.execute("UPDATE hrm_merit_lines SET basic=? WHERE plan_id=? AND employee_code='MP-1'", (now["MP-1"]["basic"], rp))
        c.commit()
        now = lines(rp)
        # MP-5 is the HR user mp.hr: somebody who can open plans never reads their own unsigned result there
        own = cycle("APC-5", "open", 5, {"MP-5": ("calibration", "2.00", None), "MP-1": ("completed", "4.25", 4)})
        MP.take_ratings(boss, rp, {"appraisal_id": str(own), "unsigned": "1"})
        check("people who can open plans are not taken before HR signs", lines(rp)["MP-5"]["pa_pct"] == now["MP-5"]["pa_pct"] and MP.detail(hr, rp)["rated"]["waiting"] == 1)
        now = lines(rp)
        empty = cycle("APC-4", "open", 5, {"MP-1": ("calibration", "3.00", None)})
        check("nothing signed: refused, nothing changed", MP.take_ratings(hr, rp, {"appraisal_id": str(empty)}) == "hrm.comp.mp.err.none_rated" and lines(rp) == now)
        up = cycle("APC-6", "open", 5, {"MP-1": ("completed", "4.25", 4), "MP-2": ("manager_confirm", "3.95", None)})
        MP.take_ratings(hr, rp, {"appraisal_id": str(up)})
        check("marks the manager above has not confirmed yet are waiting, not missing", MP.detail(hr, rp)["rated"]["waiting"] == 1, MP.detail(hr, rp)["rated"])
        r = cl["mp.hr"].post(f"/hr/comp/plans/{rp}/ratings", data={"_csrf": "tok", "appraisal_id": year})
        html = cl["mp.hr"].get(f"/hr/comp/plans/{rp}").get_data(as_text=True)
        check("through the page, which then shows where the ratings came from", r.status_code == 302 and "APC-1" in html and "hrm.comp.mp.rated.waiting" in html)
        check("a copy remembers it", MP.detail(hr, MP.copy_plan(hr, rp)[0])["rated"]["ref"] == "APC-1")
        for x in c.execute("SELECT id FROM hrm_merit_plans WHERE rated_json IS NOT NULL").fetchall():
            MP.delete_plan(hr, x["id"])

        # ---- who sees what -------------------------------------------------------------------------
        url = f"/hr/comp/plans/{pid}"
        want = {"mp.hr": (200, 200, 200, 200), "mp.maker": (200, 200, 200, 200), "mp.pay": (200, 200, 200, 404), "mp.adm": (200, 404, 404, 404),
                "mp.dept": (200, 404, 404, 404), "mp.plain": (403, 403, 403, 403)}
        from app.security import user_has_permission as has
        for who, codes in want.items():
            got = tuple(cl[who].get(u).status_code for u in ("/hr/comp/plans", url, f"/hr/comp/plans/line/{L['MP-1']['id']}", url + "/export"))
            if codes[1] == 200:
                codes = codes[:3] + ((200 if has(U(who), "hrm_data_export") else 404),)
            if codes[1] == 200 and not has(U(who), "hrm_pay_amounts_view"):
                codes = (200, 404, 404, 404)
            check(f"{who}: list / plan / line / export = {codes}", got == codes, got)
        for who in ("mp.adm", "mp.dept"):
            html = cl[who].get("/hr/comp/plans").get_data(as_text=True)
            check(f"{who}: no plan name or amount on the list", "Plan A" not in html and "hrm.comp.mp.locked" in html)
        r = cl["mp.pay"].post(url + "/rules", data=dict(rform(), _csrf="tok"))
        check("view-only role cannot post rules", r.status_code == 403, r.status_code)
        r = cl["mp.hr"].post(url + "/rules", data=dict(rform(flat_pct="7,5", meal_new="33", g_2_value=""), _csrf="tok"))
        html = r.get_data(as_text=True)
        check("a refused rules form keeps what was typed and names the field", r.status_code == 200 and 'value="7,5"' in html and
              'value="33"' in html and "hrm.comp.mp.n.flat_pct" in html.split("TC_FLASH")[1][:300] and 'id="rules" open' in html)
        r = cl["mp.dept"].post(url + "/copy", data={"_csrf": "tok"})
        check("a department-limited account cannot copy a plan", c.execute("SELECT COUNT(*) AS n FROM hrm_merit_plans").fetchone()["n"] == 2, r.status_code)
        html = cl["mp.hr"].get(url).get_data(as_text=True)
        check("a name is escaped, amounts are shown", "=2+2" in html and "5,632.33" in html)
        r = cl["mp.hr"].post("/hr/comp/plans", data=dict(form, _csrf="tok", name="Web", file=(book(), "list.xlsx")), content_type="multipart/form-data")
        check("upload through the page", r.status_code == 302 and "/hr/comp/plans/" in r.location, r.status_code)
        r = cl["mp.hr"].post("/hr/comp/plans", data=dict(form, _csrf="tok", name="Web", file=(book(people=wrong), "x.xlsx")), content_type="multipart/form-data")
        check("a refused upload shows the rows", r.status_code == 200 and "5: Group" in r.get_data(as_text=True), r.status_code)
        from app.hrm.comp import schema as MS
        for t, col in (("hrm_merit_plans", "rated_json"), ("hrm_merit_lines", "unsigned_json")):
            names = ", ".join(k for k in c.execute(f"SELECT * FROM {t}").fetchone().keys() if k != col)
            c.execute(f"CREATE TABLE old_t AS SELECT {names} FROM {t}")
            c.execute(f"DROP TABLE {t}")
            c.execute(f"ALTER TABLE old_t RENAME TO {t}")
        c.commit()
        MS.create_and_seed(c)
        check("a database that tried the first version of merit plans is brought up to date", cl["mp.hr"].get("/hr/comp/plans").status_code == 200 and
              cl["mp.hr"].get(url).status_code == 200)
        check("every write is audited", {r["action"] for r in c.execute("SELECT action FROM audit_logs WHERE action LIKE 'hrm_merit%'")} >=
              {"hrm_merit_plan_create", "hrm_merit_line", "hrm_merit_rules", "hrm_merit_plan_copy", "hrm_merit_send", "hrm_merit_plan_delete"})
        c.close()
    print("\n" + ("ALL OK" if not FAIL else f"{len(FAIL)} FAILED: {FAIL}"))
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(run())
