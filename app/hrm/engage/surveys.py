"""
HR lane H — surveys (ported from the HR package's surveys service).

  draft (builder: questions of type scale 1-5 / single / multi / yes-no / text) ->
  launch now, or schedule (opens_on: the daily sweep launches it) -> open (audience
  snapshot = invitations, bell to each) -> close (or the daily sweep after closes_on).

Privacy:
  * anonymity_mode anonymous: the response has no employee, no time; the invitation
    keeps only `responded` (no time). The answer waits in hrm_survey_staged and a later
    transaction moves it, shuffled, in a batch of at least the threshold (flush), so the
    stored answer cannot be paired with one invitation by transaction id or row order;
    its department is kept only once that department has threshold-many respondents.
    confidential: the employee is stored for follow-up but never shown.
    identified: answers may be read per person by results viewers.
  * min_group_size is never below the company floor (hrm_settings eng.min_group_size,
    default 5, never below 3; only the HR Manager may change it). For anonymous /
    confidential surveys the results are WITHHELD while fewer responses than that exist,
    every question answered by fewer people than that is withheld on its own, and in the
    per-department breakdown every department under the threshold is withheld (and a
    department's score for a question fewer than threshold of its people answered); when
    the withheld remainder would be re-derivable (overall minus the shown groups) the
    next-smallest group is withheld too, until the remainder is itself large enough or
    nothing is shown.
  * a launch to fewer people than the threshold is refused for anonymous / confidential.
"""
import json
import logging
import random

from app.db import get_db, utcnow
from app.hrm import workflow as wf
from app.hrm.core import services as core

from .services import (EM, ER, LANGS, Err, L, _date, _int, _run, _txt, _users, audience_from_form, audience_label,
                       can, lang_of, members, need, parse_audience, today, tx, _bell)

log = logging.getLogger("tc.hrm.engage")
MODES = ("anonymous", "confidential", "identified")
Q_TYPES = ("scale", "single", "multi", "yesno", "text")
SCALE = ("1", "2", "3", "4", "5")
MAX_Q = 40
FLOOR_MIN = 3
FLOOR_PERM = "hrm_engage_privacy"      # HR Manager only (factory_manager's emergency right does not reach it)


def floor():
    try:
        return max(FLOOR_MIN, int(wf._settings().get("eng.min_group_size") or 5))
    except (TypeError, ValueError):
        return 5


def set_floor(value, user):
    def go(conn):
        need(user, FLOOR_PERM)
        v = _int(value)
        if v is None or not FLOOR_MIN <= v <= 100:
            raise Err("hrm.eng.err.floor")
        conn.execute("UPDATE hrm_settings SET value=?, updated_at=?, updated_by=? WHERE key='eng.min_group_size'",
                     (str(v), utcnow(), user.get("username")))
        core.audit(conn, user, "hrm_eng_survey_floor", str(v))
        return v
    return _run(go)


def _survey(conn, sid):
    r = conn.execute("SELECT * FROM hrm_surveys WHERE id=?", (sid,)).fetchone()
    return dict(r) if r else None


def questions(conn, sid):
    out = []
    for r in conn.execute("SELECT * FROM hrm_survey_q WHERE survey_id=? ORDER BY ord, id", (sid,)).fetchall():
        q = dict(r)
        q["options"] = json.loads(q["options_json"] or "[]")
        out.append(q)
    return out


def threshold(s):
    return max(int(s.get("min_group_size") or 0), floor())


def survey_save(form, user, sid=None):
    def go(conn):
        need(user, EM)
        s = _survey(conn, sid) if sid else None
        if sid and not s:
            raise Err("hrm.eng.err.not_found")
        if s and s["status"] != "draft":
            raise Err("hrm.eng.err.not_draft")
        vals = {}
        for lg in LANGS:
            vals[f"title_{lg}"] = _txt(form.get(f"title_{lg}"), 200) or None
            vals[f"intro_{lg}"] = _txt(form.get(f"intro_{lg}"), 2000) or None
        if not vals["title_en"]:
            raise Err("hrm.eng.err.title")
        mode = form.get("anonymity_mode")
        if mode not in MODES:                  # never silently store an unknown mode (HR package P0-12)
            raise Err("hrm.eng.err.mode")
        vals["anonymity_mode"] = mode
        vals["min_group_size"] = max(floor(), _int(form.get("min_group_size")) or 0)
        vals["audience_json"] = json.dumps(audience_from_form(form, conn))
        vals["closes_on"] = _date(form.get("closes_on"))
        if vals["closes_on"] and vals["closes_on"] < today().isoformat():
            raise Err("hrm.eng.err.past")
        vals["opens_on"] = _date(form.get("opens_on"))
        if vals["opens_on"] and (vals["opens_on"] <= today().isoformat()
                                 or (vals["closes_on"] and vals["closes_on"] < vals["opens_on"])):
            raise Err("hrm.eng.err.opens_on")
        now = utcnow()
        if s:
            conn.execute(f"UPDATE hrm_surveys SET {', '.join(k + '=?' for k in vals)}, updated_at=? WHERE id=?",
                         list(vals.values()) + [now, sid])
            core.audit(conn, user, "hrm_eng_survey_update", f"survey {sid}")
            return sid
        cols = list(vals) + ["status", "created_by", "created_at", "updated_at"]
        new = conn.execute(f"INSERT INTO hrm_surveys ({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                           list(vals.values()) + ["draft", user["id"], now, now]).lastrowid
        conn.execute("UPDATE hrm_surveys SET ref=? WHERE id=?", (f"SRV-{new:05d}", new))
        core.audit(conn, user, "hrm_eng_survey_create", f"survey {new}")
        return new
    return _run(go)


def _draft(conn, sid, user, status="draft"):
    need(user, EM)
    s = _survey(conn, sid)
    if not s:
        raise Err("hrm.eng.err.not_found")
    if s["status"] != status:
        raise Err("hrm.eng.err.not_draft")
    return s


def q_save(sid, form, user, qid=None):
    def go(conn):
        _draft(conn, sid, user)
        qt = form.get("q_type")
        if qt not in Q_TYPES:
            raise Err("hrm.eng.err.q_type")
        vals = {f"text_{lg}": _txt(form.get(f"text_{lg}"), 500) or None for lg in LANGS}
        if not vals["text_en"]:
            raise Err("hrm.eng.err.q_text")
        opts = []
        if qt in ("single", "multi"):
            cols = {lg: [x.strip()[:120] for x in (form.get(f"options_{lg}") or "").splitlines() if x.strip()]
                    for lg in LANGS}
            if not 2 <= len(cols["en"]) <= 20:
                raise Err("hrm.eng.err.options")
            for lg in ("ar", "tr"):
                if cols[lg] and len(cols[lg]) != len(cols["en"]):
                    raise Err("hrm.eng.err.options_count")
            opts = [{lg: (cols[lg][i] if cols[lg] else None) for lg in LANGS} for i in range(len(cols["en"]))]
        vals.update(q_type=qt, options_json=json.dumps(opts, ensure_ascii=False),
                    required=1 if form.get("required") else 0)
        if qid:
            if not (conn.execute(f"UPDATE hrm_survey_q SET {', '.join(k + '=?' for k in vals)} WHERE id=? AND "
                                 "survey_id=?", list(vals.values()) + [qid, sid]).rowcount or 0):
                raise Err("hrm.eng.err.not_found")
            return qid
        n = conn.execute("SELECT COUNT(*) AS n, MAX(ord) AS m FROM hrm_survey_q WHERE survey_id=?", (sid,)).fetchone()
        if int(n["n"] or 0) >= MAX_Q:
            raise Err("hrm.eng.err.too_many")
        vals.update(survey_id=sid, ord=int(n["m"] or 0) + 1)
        return conn.execute(f"INSERT INTO hrm_survey_q ({', '.join(vals)}) VALUES ({','.join('?' * len(vals))})",
                            list(vals.values())).lastrowid
    return _run(go)


def q_delete(sid, qid, user):
    def go(conn):
        _draft(conn, sid, user)
        if not (conn.execute("DELETE FROM hrm_survey_q WHERE id=? AND survey_id=?", (qid, sid)).rowcount or 0):
            raise Err("hrm.eng.err.not_found")
        return qid
    return _run(go)


def q_move(sid, qid, step, user):
    """Swap a question with its neighbour (step -1 up, +1 down)."""
    def go(conn):
        _draft(conn, sid, user)
        qs = questions(conn, sid)
        i = next((n for n, q in enumerate(qs) if q["id"] == qid), None)
        if i is None:
            raise Err("hrm.eng.err.not_found")
        j = i + (1 if step > 0 else -1)
        if 0 <= j < len(qs):
            qs[i], qs[j] = qs[j], qs[i]
        for n, q in enumerate(qs):
            conn.execute("UPDATE hrm_survey_q SET ord=? WHERE id=?", (n + 1, q["id"]))
        return qid
    return _run(go)


def _reach(conn, s):
    """Reachable audience, refused when a launch could not keep its privacy promise."""
    if not questions(conn, s["id"]):
        raise Err("hrm.eng.err.no_questions")
    reach = [x for x in members(conn, parse_audience(s["audience_json"])) if x["user_id"]]
    if not reach:
        raise Err("hrm.eng.err.no_audience")
    if s["anonymity_mode"] != "identified" and len(reach) < threshold(s):
        raise Err("hrm.eng.err.audience_small")
    return reach


def schedule(sid, user):
    """Draft -> scheduled: the daily sweep opens it on opens_on (checked now and again then)."""
    def go(conn):
        s = _draft(conn, sid, user)
        if not s.get("opens_on") or s["opens_on"] <= today().isoformat():
            raise Err("hrm.eng.err.opens_on")
        _reach(conn, s)
        conn.execute("UPDATE hrm_surveys SET status='scheduled', updated_at=? WHERE id=? AND status='draft'",
                     (utcnow(), sid))
        core.audit(conn, user, "hrm_eng_survey_schedule", f"{s['ref']} on {s['opens_on']}")
        return sid
    return _run(go)


def unschedule(sid, user):
    def go(conn):
        _draft(conn, sid, user, "scheduled")
        conn.execute("UPDATE hrm_surveys SET status='draft', updated_at=? WHERE id=?", (utcnow(), sid))
        core.audit(conn, user, "hrm_eng_survey_unschedule", f"survey {sid}")
        return sid
    return _run(go)


def launch_due():
    """Scheduler: open scheduled surveys whose day has come, as their author. A survey that can no
    longer open (author lost the right, audience under the threshold) goes back to draft + a bell."""
    conn = get_db()
    try:
        due = [dict(r) for r in conn.execute("SELECT id, created_by, title_en, title_ar, title_tr FROM hrm_surveys "
                                             "WHERE status='scheduled' AND opens_on<=?",
                                             (today().isoformat(),)).fetchall()]
        authors = {r["id"]: dict(r) for r in conn.execute(
            "SELECT * FROM users WHERE is_active=1 AND id IN (%s)" % ",".join("?" * len(due)),
            [d["created_by"] or -1 for d in due]).fetchall()} if due else {}
    finally:
        conn.close()
    n = 0
    for d in due:
        author = authors.get(d["created_by"])
        ok, val = launch(d["id"], author, "scheduled") if author else (False, "hrm.eng.err.forbidden")
        if ok:
            n += 1
            continue

        def back(conn, d=d, author=author, val=val):
            conn.execute("UPDATE hrm_surveys SET status='draft', updated_at=? WHERE id=? AND status='scheduled'",
                         (utcnow(), d["id"]))
            if author:
                lg = lang_of(author)
                _bell(conn, author["username"], "hrm.eng.bell.sv_fail_title", "hrm.eng.bell.sv_fail_msg",
                      f"/hr/surveys-admin/{d['id']}", f"hrm:eng:svfail:{d['id']}:{today().isoformat()}", lg,
                      severity="warning", title=L(d, "title", lg), why=tx(val, lg))
        _run(back)
    return n


def launch(sid, user, _from="draft"):
    def go(conn):
        s = _draft(conn, sid, user, _from)
        reach = _reach(conn, s)
        if not (conn.execute("UPDATE hrm_surveys SET status='open', launched_at=?, invite_count=?, updated_at=? "
                             "WHERE id=? AND status=?", (utcnow(), len(reach), utcnow(), sid, _from)).rowcount or 0):
            raise Err("hrm.eng.err.not_draft")
        for x in reach:          # only reachable people are invited: a survey is answered online
            conn.execute("INSERT OR IGNORE INTO hrm_survey_invites (survey_id, employee_id, user_id, dept_id, responded) "
                         "VALUES (?,?,?,?,0)", (sid, x["employee_id"], x["user_id"], x["dept_id"]))
        for u in _users(conn, [x["user_id"] for x in reach]).values():
            lg = lang_of(u)
            _bell(conn, u["username"], "hrm.eng.bell.survey_title", "hrm.eng.bell.survey_msg", f"/hr/surveys/{sid}",
                  f"hrm:eng:survey:{sid}:{u['username']}", lg, title=L(s, "title", lg))
        core.audit(conn, user, "hrm_eng_survey_launch", f"{s['ref']} to {len(reach)}")
        return len(reach)
    return _run(go)


def close(sid, user):
    def go(conn):
        need(user, EM)
        if not (conn.execute("UPDATE hrm_surveys SET status='closed', closed_at=?, updated_at=? WHERE id=? AND "
                             "status='open'", (utcnow(), utcnow(), sid)).rowcount or 0):
            raise Err("hrm.eng.err.not_open")
        core.audit(conn, user, "hrm_eng_survey_close", f"survey {sid}")
        return sid
    res = _run(go)
    if res[0]:
        _flush(sid, final=True)
    return res


def close_due():
    conn = get_db()
    try:
        ids = [r["id"] for r in conn.execute("SELECT id FROM hrm_surveys WHERE status='open' AND closes_on IS NOT NULL "
                                             "AND closes_on<?", (today().isoformat(),)).fetchall()]
        for sid in ids:
            conn.execute("UPDATE hrm_surveys SET status='closed', closed_at=?, updated_at=? WHERE id=? AND status='open'",
                         (utcnow(), utcnow(), sid))
        conn.commit()
    finally:
        conn.close()
    for sid in ids:
        _flush(sid, final=True)
    return len(ids)


def flush(conn, sid, final=False):
    """Move staged anonymous answers of one survey into hrm_survey_responses, in the CALLER's
    transaction (never the one that flipped an invitation). A staged answer is ready when it has
    no department or its department has >= threshold respondents; ready answers move only as a
    batch of >= threshold, shuffled. final (survey closed): everything moves, a department under
    the threshold dropped. Returns the number moved."""
    s = _survey(conn, sid)
    if not s:
        return 0
    thr = threshold(s)
    staged = [dict(r) for r in conn.execute("SELECT id, group_id, answers_json FROM hrm_survey_staged WHERE survey_id=?",
                                            (sid,)).fetchall()]
    if not staged:
        return 0
    big = {r["dept_id"] for r in conn.execute("SELECT dept_id FROM hrm_survey_invites WHERE survey_id=? AND responded=1 "
                                              "AND dept_id IS NOT NULL GROUP BY dept_id HAVING COUNT(*)>=?",
                                              (sid, thr)).fetchall()}
    ready = [r for r in staged if r["group_id"] is None or r["group_id"] in big]
    if final:
        ready = staged
    elif len(ready) < thr:
        return 0
    random.SystemRandom().shuffle(ready)
    for r in ready:
        if not (conn.execute("DELETE FROM hrm_survey_staged WHERE id=?", (r["id"],)).rowcount or 0):
            raise Err("hrm.eng.err.busy")          # another pass moved it first: roll this one back
        conn.execute("INSERT INTO hrm_survey_responses (survey_id, employee_id, group_id, answers_json, submitted_at) "
                     "VALUES (?,?,?,?,?)", (sid, None, r["group_id"] if r["group_id"] in big else None,
                                            r["answers_json"], None))
    return len(ready)


def flush_all():
    """Scheduler: every survey with staged answers (open: batches only; closed: everything)."""
    conn = get_db()
    try:
        ids = [(r["survey_id"], r["status"]) for r in conn.execute(
            "SELECT DISTINCT g.survey_id, s.status FROM hrm_survey_staged g JOIN hrm_surveys s ON s.id=g.survey_id"
        ).fetchall()]
    finally:
        conn.close()
    return sum(_flush(sid, final=st == "closed") for sid, st in ids)


def _flush(sid, final=False):
    """flush() in its own transaction; never raises (the answer itself is already saved)."""
    try:
        ok, k = _run(lambda conn: flush(conn, sid, final))
        return k if ok else 0
    except Exception:
        log.warning("survey flush failed for %s", sid, exc_info=True)
        return 0


def remind(sid, user):
    """Bell to invitees who have not answered (once per Cairo day)."""
    def go(conn):
        need(user, EM)
        s = _survey(conn, sid)
        if not s or s["status"] != "open":
            raise Err("hrm.eng.err.not_open")
        ids = [r["user_id"] for r in conn.execute("SELECT user_id FROM hrm_survey_invites WHERE survey_id=? AND "
                                                  "responded=0", (sid,)).fetchall()]
        n = 0
        for u in _users(conn, ids).values():
            lg = lang_of(u)
            if _bell(conn, u["username"], "hrm.eng.bell.survey_title", "hrm.eng.bell.survey_remind",
                     f"/hr/surveys/{sid}", f"hrm:eng:survrem:{sid}:{u['username']}:{today().isoformat()}", lg,
                     title=L(s, "title", lg)):
                n += 1
        return n
    return _run(go)


def list_surveys(lang="en"):
    conn = get_db()
    try:
        rows = [dict(r) for r in conn.execute("SELECT s.*, (SELECT COUNT(*) FROM hrm_survey_invites i WHERE "
                                              "i.survey_id=s.id AND i.responded=1) AS responded, (SELECT COUNT(*) "
                                              "FROM hrm_survey_q q WHERE q.survey_id=s.id) AS q_n FROM hrm_surveys s "
                                              "ORDER BY s.id DESC LIMIT 300").fetchall()]
        for r in rows:
            r["title"] = L(r, "title", lang)
            r["rate"] = round(100 * r["responded"] / r["invite_count"]) if r["invite_count"] else 0
        return rows
    finally:
        conn.close()


def survey_detail(sid, lang="en"):
    conn = get_db()
    try:
        s = _survey(conn, sid)
        if not s:
            return None
        s["title"], s["intro"] = L(s, "title", lang), L(s, "intro", lang)
        s["aud"] = parse_audience(s["audience_json"])
        s["aud_label"] = audience_label(conn, s["aud"], lang)
        s["questions"] = questions(conn, sid)
        for q in s["questions"]:
            q["text"] = L(q, "text", lang)
            q["opt_labels"] = [o.get(lang) or o.get("en") for o in q["options"]]
            q["opt_lines"] = {lg: "\n".join((o.get(lg) or "") for o in q["options"]).strip() for lg in LANGS}
        s["responded"] = conn.execute("SELECT COUNT(*) AS n FROM hrm_survey_invites WHERE survey_id=? AND responded=1",
                                      (sid,)).fetchone()["n"]
        s["threshold"] = threshold(s)
        if s["status"] == "draft":
            m = members(conn, s["aud"])
            s["preview"] = {"employees": len(m), "reachable": sum(1 for x in m if x["user_id"])}
        return s
    finally:
        conn.close()


# ---- employee side ---------------------------------------------------------------------------
def my_surveys(user, lang="en"):
    conn = get_db()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT s.id, s.ref, s.title_en, s.title_ar, s.title_tr, s.anonymity_mode, s.closes_on, i.responded, "
            "(SELECT COUNT(*) FROM hrm_survey_q q WHERE q.survey_id=s.id) AS q_n FROM hrm_survey_invites i "
            "JOIN hrm_surveys s ON s.id=i.survey_id WHERE i.user_id=? AND s.status='open' ORDER BY i.responded, s.id DESC",
            (user["id"],)).fetchall()]
        for r in rows:
            r["title"] = L(r, "title", lang)
        return rows
    finally:
        conn.close()


def for_response(user, sid, lang="en"):
    conn = get_db()
    try:
        inv = conn.execute("SELECT responded FROM hrm_survey_invites WHERE survey_id=? AND user_id=?",
                           (sid, user["id"])).fetchone()
        s = _survey(conn, sid) if inv else None
        if not s or s["status"] not in ("open", "closed"):
            return None
        s["title"], s["intro"] = L(s, "title", lang), L(s, "intro", lang)
        s["responded"] = bool(inv["responded"])
        s["questions"] = questions(conn, sid)
        for q in s["questions"]:
            q["text"] = L(q, "text", lang)
            q["opt_labels"] = [o.get(lang) or o.get("en") for o in q["options"]]
        return s
    finally:
        conn.close()


def _answers(qs, form):
    out = {}
    for q in qs:
        k = f"q{q['id']}"
        t = q["q_type"]
        if t == "multi":
            vals = form.getlist(k)
            allowed = {str(i) for i in range(len(q["options"]))}
            if any(v not in allowed for v in vals):
                raise Err("hrm.eng.err.answer")
            v = sorted(set(vals), key=int) or None
        else:
            v = (form.get(k) or "").strip() or None
            if v is not None:
                if t == "scale" and v not in SCALE:
                    raise Err("hrm.eng.err.answer")
                if t == "yesno" and v not in ("yes", "no"):
                    raise Err("hrm.eng.err.answer")
                if t == "single" and v not in {str(i) for i in range(len(q["options"]))}:
                    raise Err("hrm.eng.err.answer")
                if t == "text":
                    v = v[:2000]
        if v is None and q["required"]:
            raise Err("hrm.eng.err.required")
        if v is not None:
            out[str(q["id"])] = v
    return out


def submit(user, sid, form):
    def go(conn):
        s = _survey(conn, sid)
        if not s or s["status"] != "open":
            raise Err("hrm.eng.err.not_open")
        inv = conn.execute("SELECT id, employee_id, dept_id, responded FROM hrm_survey_invites WHERE survey_id=? AND "
                           "user_id=?", (sid, user["id"])).fetchone()
        if not inv:
            raise Err("hrm.eng.err.not_invited")
        answers = _answers(questions(conn, sid), form)
        anon = s["anonymity_mode"] == "anonymous"
        if not (conn.execute("UPDATE hrm_survey_invites SET responded=1, responded_at=? WHERE id=? AND responded=0",
                             (None if anon else utcnow(), inv["id"])).rowcount or 0):
            raise Err("hrm.eng.err.already")
        body = json.dumps(answers, ensure_ascii=False)
        if anon:                # waits for a shuffled batch written by another transaction (flush)
            conn.execute("INSERT INTO hrm_survey_staged (survey_id, group_id, answers_json) VALUES (?,?,?)",
                         (sid, inv["dept_id"], body))
            return sid
        group = None
        if inv["dept_id"]:      # a department is kept only when it is large enough to hide in
            n = conn.execute("SELECT COUNT(*) AS n FROM hrm_survey_invites WHERE survey_id=? AND dept_id=?",
                             (sid, inv["dept_id"])).fetchone()["n"]
            group = inv["dept_id"] if n >= threshold(s) or s["anonymity_mode"] == "identified" else None
        conn.execute("INSERT INTO hrm_survey_responses (survey_id, employee_id, group_id, answers_json, submitted_at) "
                     "VALUES (?,?,?,?,?)", (sid, inv["employee_id"], group, body, utcnow()))
        # no audit row here: a per-user event with a time would re-identify an anonymous answer
        return sid
    res = _run(go)
    if res[0]:
        _flush(sid)
    return res


# ---- results ---------------------------------------------------------------------------------
def suppress(groups, thr, extra=0):
    """groups: [(key, n)] -> (shown keys, withheld total). Primary: every group under thr
    (plus `extra` responses that carry no group). Secondary: while the withheld remainder is
    >0 and <thr (re-derivable as total minus the shown groups), also withhold the smallest
    shown group."""
    shown = sorted([g for g in groups if g[1] >= thr], key=lambda g: (g[1], str(g[0])))
    rest = extra + sum(n for _, n in groups if n < thr)
    while shown and 0 < rest < thr:
        rest += shown.pop(0)[1]
    return [k for k, _ in shown], rest


def _agg(q, answers):
    vals = [a.get(str(q["id"])) for a in answers if str(q["id"]) in a]
    t = q["q_type"]
    out = {"type": t, "n": len(vals)}
    if t == "scale":
        nums = [int(v) for v in vals if str(v) in SCALE]
        out["labels"] = list(SCALE)
        out["counts"] = [sum(1 for x in nums if x == i) for i in range(1, 6)]
        out["avg"] = round(sum(nums) / len(nums), 2) if nums else None
    elif t == "yesno":
        out["labels"] = ["yes", "no"]
        out["counts"] = [sum(1 for v in vals if v == "yes"), sum(1 for v in vals if v == "no")]
        out["avg"] = round(100 * out["counts"][0] / len(vals)) if vals else None      # % yes
    elif t in ("single", "multi"):
        out["labels"] = q["opt_labels"]
        flat = [x for v in vals for x in (v if isinstance(v, list) else [v])]
        out["counts"] = [sum(1 for x in flat if str(x) == str(i)) for i in range(len(q["options"]))]
    else:
        out["texts"] = sorted(str(v) for v in vals)          # sorted: never in submission order
    return out


def results(user, sid, lang="en"):
    """Aggregates for results viewers. Returns None (no right / no survey) or a dict with
    'withheld' True when the privacy threshold is not met."""
    if not can(user, ER):
        return None
    conn = get_db()
    try:
        s = _survey(conn, sid)
        if not s or s["status"] == "draft":
            return None
        thr = threshold(s)
        s["title"] = L(s, "title", lang)
        qs = questions(conn, sid)
        for q in qs:
            q["text"] = L(q, "text", lang)
            q["opt_labels"] = [o.get(lang) or o.get("en") for o in q["options"]]
        rows = [dict(r) for r in conn.execute("SELECT group_id, answers_json, employee_id FROM hrm_survey_responses "
                                              "WHERE survey_id=? UNION ALL SELECT group_id, answers_json, NULL FROM "
                                              "hrm_survey_staged WHERE survey_id=?", (sid, sid)).fetchall()]
        invited = s["invite_count"] or 0
        out = {"survey": s, "threshold": thr, "n": len(rows), "invited": invited,
               "rate": round(100 * len(rows) / invited) if invited else 0, "questions": [], "groups": [],
               "withheld": s["anonymity_mode"] != "identified" and len(rows) < thr, "other_n": 0}
        if out["withheld"]:
            return out
        answers = [json.loads(r["answers_json"] or "{}") for r in rows]
        named = s["anonymity_mode"] == "identified"
        out["questions"] = [{"q": q, "agg": _agg(q, answers)} for q in qs]
        for x in out["questions"]:        # an optional question few people answered is withheld on its own
            if not named and x["agg"]["n"] < thr:
                x["agg"] = {"type": x["q"]["q_type"], "n": x["agg"]["n"], "withheld": True}
        # per-department breakdown of the scale / yes-no questions, with small-group suppression
        counts = {}
        for r in rows:
            counts[r["group_id"]] = counts.get(r["group_id"], 0) + 1
        if s["anonymity_mode"] == "identified":
            shown, other = [k for k in counts if k is not None], counts.get(None, 0)
        else:
            shown, other = suppress([(k, n) for k, n in counts.items() if k is not None], thr, counts.get(None, 0))
        names = {}
        if shown:
            for d in conn.execute(f"SELECT id, name_en, name_ar, name_tr FROM hrm_departments WHERE id IN "
                                  f"({','.join('?' * len(shown))})", shown).fetchall():
                names[d["id"]] = L(dict(d), "name", lang)
        for g in sorted(shown, key=lambda k: names.get(k, "")):
            ga = [json.loads(r["answers_json"] or "{}") for r in rows if r["group_id"] == g]
            scores = []
            for q in qs:
                a = _agg(q, ga) if q["q_type"] in ("scale", "yesno") else None
                scores.append(a["avg"] if a and (named or a["n"] >= thr) else None)
            out["groups"].append({"name": names.get(g, "—"), "n": len(ga), "scores": scores})
        out["other_n"] = other if other >= thr or s["anonymity_mode"] == "identified" else 0
        out["other_withheld"] = 0 < other < thr and s["anonymity_mode"] != "identified"
        if s["anonymity_mode"] == "identified":       # per-person answers: identified surveys only
            ids = [r["employee_id"] for r in rows if r["employee_id"]]
            emps = {}
            for i in ids:
                e = core.get_employee(conn, i, lang)
                if e:
                    emps[i] = f"{e['display_name']} ({e['employee_code']})"
            out["people"] = [{"name": emps.get(r["employee_id"], "—"), "answers": json.loads(r["answers_json"])}
                             for r in rows]
        return out
    finally:
        conn.close()
