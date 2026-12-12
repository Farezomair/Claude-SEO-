"""Daily lead digest emailed to the owner, plus the audit hand-off."""
from collections import Counter
from pathlib import Path

from . import config, db, mailer, sequence

FUNNEL = [
    ("audit_requested", "Said yes, audit to build"),
    ("warm", "Said thanks, offered more (warm)"),
    ("needs_owner", "Waiting on your reply"),
    ("handed_off", "Handed to you (call or post-audit reply)"),
    ("audit_sent", "Audit sent, follow-ups running"),
    ("pa_fu1_sent", "Audit sent, 1 follow-up done"),
    ("email1_sent", "First email sent"),
    ("fu1_sent", "Follow-up 1 sent"),
    ("sequence_finished", "No reply, sequence finished"),
    ("later", "Not now (recontact later)"),
    ("ooo", "Out of office or auto reply (paused)"),
    ("wrong_inbox", "Wrong inbox (stopped, needs a better contact)"),
    ("dnc", "Do not contact"),
    ("bounced", "Bounced"),
    ("drafted", "Drafted, ready to send"),
    ("needs_review", "Draft needs your review"),
    ("skipped", "Skipped (not a fit)"),
    ("new", "Not researched yet"),
]


LINK = "Link outreach"
FOLLOWUPS = ("fu1", "fu2", "link_fu1", "pa_fu1", "pa_fu2")
HUMAN = ("interested", "question", "not_now", "unsubscribe", "wrong_person", "call_request", "thanks", "other")


def stats(con, since_iso=None) -> dict:
    """Running totals for cold email (treatment centers) and link outreach, all time or since a date (UTC iso)."""
    import json as _json
    cond, args = ("", ()) if not since_iso else (" AND COALESCE(m.sent_at, m.created_at) >= ?", (since_iso,))
    rows = con.execute(f"""SELECT m.kind, m.direction, m.status, m.classification, m.prospect_id,
                                  COALESCE(p.website_check,'') AS wc
                           FROM messages m JOIN prospects p ON p.id=m.prospect_id
                           WHERE ((m.direction='out' AND m.status='sent') OR m.direction='in'){cond}""", args).fetchall()
    out = {}
    for track, is_link in (("centers", False), ("links", True)):
        rs = [r for r in rows if (r["wc"] == LINK) == is_link]
        sent = [r for r in rs if r["direction"] == "out"]
        firsts = {r["prospect_id"] for r in sent if r["kind"] == "email1"}
        inbound = [r for r in rs if r["direction"] == "in"]
        cats = {}
        human_people = set()
        for r in inbound:
            try:
                c = _json.loads(r["classification"] or "{}").get("category", "other")
            except ValueError:
                c = "other"
            cats[c] = cats.get(c, 0) + 1
            if c in HUMAN:
                human_people.add(r["prospect_id"])
        k = {}
        for r in sent:
            k[r["kind"]] = k.get(r["kind"], 0) + 1
        out[track] = {
            "contacted": len(firsts),
            "first_emails": k.get("email1", 0),
            "follow_ups": sum(k.get(x, 0) for x in FOLLOWUPS),
            "follow_up_1": k.get("fu1", 0) + k.get("link_fu1", 0),
            "follow_up_2": k.get("fu2", 0),
            "audits_sent": k.get("audit", 0),
            "auto_replies_sent": sum(v for x, v in k.items() if x.endswith("_ack")),
            "total_sent": len(sent),
            "replies": len(inbound),
            "people_replied": len(human_people),
            "reply_rate_pct": round(100 * len(human_people) / len(firsts), 1) if firsts else 0.0,
            "reply_types": cats,
        }
    if not since_iso:
        st = {r["status"]: r["n"] for r in con.execute(
            "SELECT status, COUNT(*) AS n FROM prospects WHERE COALESCE(website_check,'') <> ? GROUP BY status", (LINK,))}
        out["centers"].update(bounced=st.get("bounced", 0), opted_out=st.get("dnc", 0),
                              said_yes=st.get("audit_requested", 0) + st.get("audit_sent", 0) + st.get("pa_fu1_sent", 0),
                              warm=st.get("warm", 0), handed_to_you=st.get("handed_off", 0),
                              sequence_finished_no_reply=st.get("sequence_finished", 0))
    return out


def daily(con, days=14) -> list:
    """Emails actually sent per day (New York time), newest first: centers' first emails, follow-ups, link outreach, other."""
    from datetime import timedelta
    start = (sequence.now_et() - timedelta(days=days)).astimezone(sequence.ZoneInfo("UTC")).isoformat()
    rows = con.execute("""SELECT m.kind, m.sent_at, COALESCE(p.website_check,'') AS wc FROM messages m JOIN prospects p ON p.id=m.prospect_id
                          WHERE m.direction='out' AND m.status='sent' AND m.sent_at>=?""", (start,)).fetchall()
    by = {}
    for r in rows:
        d = sequence.to_et(r["sent_at"]).date().isoformat()
        x = by.setdefault(d, {"date": d, "first_emails": 0, "follow_ups": 0, "link_requests": 0, "link_nudges": 0, "other": 0, "total": 0})
        link = r["wc"] == LINK
        if r["kind"] == "email1":
            x["link_requests" if link else "first_emails"] += 1
        elif r["kind"] in ("fu1", "fu2", "pa_fu1", "pa_fu2", "link_fu1"):
            x["link_nudges" if link else "follow_ups"] += 1
        else:
            x["other"] += 1
        x["total"] += 1
    return sorted(by.values(), key=lambda v: v["date"], reverse=True)


def stats_lines(con) -> list:
    from datetime import timedelta
    week = (sequence.now_et() - timedelta(days=7)).astimezone(sequence.ZoneInfo("UTC")).isoformat()
    a, w = stats(con), stats(con, week)
    c, cw, l = a["centers"], w["centers"], a["links"]
    first = db.get_meta(con, "first_send_date") or "?"
    types = ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in sorted(c["reply_types"].items(), key=lambda x: -x[1])) or "none yet"
    return [
        f"Cold email totals (since {first}):",
        f"  Centers emailed: {c['contacted']}   (last 7 days: {cw['contacted']})",
        f"  Emails sent: {c['total_sent']} = {c['first_emails']} first emails + {c['follow_ups']} follow-ups"
        f" ({c['follow_up_1']} day-4, {c['follow_up_2']} day-9) + {c['audits_sent']} audits + {c['auto_replies_sent']} replies to them",
        f"  Last 7 days: {cw['total_sent']} sent ({cw['first_emails']} first, {cw['follow_ups']} follow-ups)",
        f"  Replies: {c['replies']} from {c['people_replied']} centers ({c['reply_rate_pct']}% reply rate). Types: {types}",
        f"  Said yes: {c['said_yes']}   Warm (said thanks): {c['warm']}   Handed to you: {c['handed_to_you']}",
        f"  Bounced: {c['bounced']}   Opted out: {c['opted_out']}   Finished with no reply: {c['sequence_finished_no_reply']}",
        f"Link outreach totals: {l['contacted']} sites asked, {l['follow_ups']} nudges, {l['people_replied']} replied",
        "",
    ]


def build_digest():
    with db.connect() as con:
        counts = Counter(r["status"] for r in con.execute("SELECT status FROM prospects"))
        today = sequence.sent_today(con)
        start = sequence.now_et().replace(hour=0, minute=0, second=0).astimezone(sequence.ZoneInfo("UTC")).isoformat()
        replies = con.execute("""SELECT p.center, p.status, m.classification FROM messages m JOIN prospects p ON p.id=m.prospect_id
                                 WHERE m.direction='in' AND m.created_at>=? ORDER BY m.id""", (start,)).fetchall()
        hot = con.execute("""SELECT id, center, website, status, notes FROM prospects
                             WHERE status IN ('audit_requested','needs_owner','handed_off') ORDER BY updated_at DESC""").fetchall()
        paused = sequence.paused(con)
    import json
    lines = [f"Outreach, {sequence.now_et():%A %b %d, %Y}", ""]
    if paused:
        lines += [f"SENDING IS PAUSED: {paused}", ""]
    with db.connect() as con:
        q = sequence.queue_status(con)
    from . import health
    h = health.check()
    lines += [f"Queue: {q['ready']} first emails ready, about {q['send_days_covered']} send days."]
    if q["send_days_covered"] < 3:
        lines += ["WARNING: the queue is low. Run the weekly research task (Scheduled in the Claude app) so sending doesn't stop."]
    if not h["relay_ok"]:
        lines += [f"WARNING: mail relay check failed: {h['relay_detail']}"]
    lines += [""]
    kinds = Counter(m["kind"] for m in today)
    lines += [f"Sent today: {len(today)} (first emails {kinds.get('email1', 0)}, follow-ups "
              f"{sum(kinds.get(k, 0) for k in FOLLOWUPS)}, other {sum(v for k, v in kinds.items() if k != 'email1' and k not in FOLLOWUPS)})",
              f"Replies today: {len(replies)}", ""]
    with db.connect() as con:
        lines += stats_lines(con)
    if hot:
        lines.append("Needs you:")
        for h in hot:
            last_note = (h["notes"] or "").split(" | ")[-1]
            lines.append(f"  #{h['id']} {h['center']} ({h['website']}): {h['status'].replace('_', ' ')}. {last_note}")
        lines.append("")
    if replies:
        lines.append("Replies today:")
        for r in replies:
            c = json.loads(r["classification"] or "{}")
            lines.append(f"  {r['center']}: {c.get('category', '?')}. {c.get('summary', '')}")
        lines.append("")
    try:
        from ..social import planner as social_planner
        lines += social_planner.digest_lines()
    except Exception as e:
        lines += [f"Facebook: status unavailable ({e})", ""]
    lines.append("Funnel:")
    for status, label in FUNNEL:
        if counts.get(status):
            lines.append(f"  {counts[status]:>4}  {label}")
    return "\n".join(lines)


def send_digest():
    cfg = config.load()
    body = build_digest()
    msg = mailer.build(cfg["digest_to"], f"Outreach digest, {sequence.now_et():%b %d}", body)
    mailer.send(msg)
    return body


def send_audit(prospect_id: int, pdf: str, first_fix: str, dry_run=False):
    path = Path(pdf)
    if not path.exists():
        raise SystemExit(f"PDF not found: {pdf}")
    first_fix = first_fix.strip()
    if not first_fix.endswith("."):
        first_fix += "."
    with db.connect() as con:
        p = con.execute("SELECT * FROM prospects WHERE id=?", (prospect_id,)).fetchone()
        if not p:
            raise SystemExit(f"No prospect #{prospect_id}")
        if p["status"] != "audit_requested":
            print(f"Note: #{prospect_id} status is {p['status']}, not audit_requested. Sending anyway.")
        from . import templates
        subject, body = templates.render("audit", **sequence.slots_for(con, p, first_fix=first_fix))
        print(body)
        if sequence.send_message(con, p, "audit", subject, body, attachment=path, dry_run=dry_run):
            if not dry_run:
                db.set_status(con, prospect_id, "audit_sent", note=f"audit: {path.name}")
            print(f"Audit sent to {p['email']}.")
            return True
        return False
