"""离线资格与待复核记录的受限查阅，按参与机构和指定设备收窄。"""

import json

from ..contract import deny, identifier, integer, missing, obj, selection
from ..evidence import receipts
from ..transfers import orders
from . import core
from .grants import load as load_grant


def scope_clause(who):
    """返回离线授权列表的可见范围 SQL 与参数。"""
    if who.role in {"planner", "ward"}:
        return "t.sender=?", (who.employer,)
    if who.role == "dispatcher":
        return "t.carrier=?", (who.employer,)
    if who.role == "receiver":
        return "t.destination=? AND g.second_worker=?", (who.employer, who.worker)
    if who.role in {"driver", "escort"}:
        return "(g.first_worker=? OR g.second_worker=?)", (who.worker, who.worker)
    if who.role == "auditor":
        return "(t.sender=? OR t.carrier=? OR t.destination=?)", (
            who.employer, who.employer, who.employer,
        )
    deny()


def visible(cx, who, grant):
    trip = orders.fetch(cx, grant["trip"])
    clause, args = scope_clause(who)
    row = cx.execute(
        f"""SELECT g.code FROM offline_grants g JOIN trips t ON t.code=g.trip
            WHERE g.code=? AND ({clause})""",
        (grant["code"], *args),
    ).fetchone()
    return row is not None, trip


def grant_projection(cx, row):
    case = cx.execute("SELECT state,reason,receipt_seq FROM offline_cases WHERE grant=?",
                      (row["code"],)).fetchone()
    result = {
        key: row[key] for key in (
            "code", "trip", "stage", "plan", "trip_version",
            "first_worker", "first_badge", "second_worker", "second_badge",
            "patient_alias", "window_start", "window_end", "registered_at",
            "registrar", "state", "fact_digest", "created_at",
        )
    }
    result["case_state"] = case["state"] if case else "awaiting"
    result["case_reason"] = case["reason"] if case else None
    result["statement_sides"] = [
        item["side"] for item in cx.execute(
            "SELECT side FROM offline_statements WHERE grant=? ORDER BY side", (row["code"],),
        )
    ]
    return result


def list_grants(cx, now, who, data):
    obj(data, optional=("trip", "stage", "state", "after", "limit"))
    clause, args = scope_clause(who)
    where = [f"({clause})"]
    params = [*args]
    if "trip" in data:
        where.append("g.trip=?")
        params.append(identifier(data["trip"], "行程编号"))
    if "stage" in data:
        where.append("g.stage=?")
        params.append(selection(data["stage"], core.STAGES, "交接阶段"))
    if "state" in data:
        where.append("g.state=?")
        params.append(selection(data["state"], {"active", "consumed", "void"}, "登记状态"))
    after = identifier(data["after"], "游标") if "after" in data else ""
    limit = integer(data.get("limit", 30), "页长", low=1, high=80)
    rows = cx.execute(
        f"""SELECT g.* FROM offline_grants g JOIN trips t ON t.code=g.trip
            WHERE {' AND '.join(where)} AND g.code>? ORDER BY g.code LIMIT ?""",
        (*params, after, limit + 1),
    ).fetchall()
    items = [grant_projection(cx, row) for row in rows[:limit]]
    return {"items": items, "next_after": items[-1]["code"] if len(rows) > limit else None}


def list_cases(cx, now, who, data):
    obj(data, optional=("state", "trip", "after", "limit"))
    clause, args = scope_clause(who)
    where = [f"({clause})"]
    params = [*args]
    if "state" in data:
        where.append("c.state=?")
        params.append(selection(data["state"], {"awaiting", "accepted", "review"}, "裁决状态"))
    else:
        where.append("c.state!='accepted'")
    if "trip" in data:
        where.append("c.trip=?")
        params.append(identifier(data["trip"], "行程编号"))
    after = identifier(data["after"], "游标") if "after" in data else ""
    limit = integer(data.get("limit", 30), "页长", low=1, high=80)
    rows = cx.execute(
        f"""SELECT c.* FROM offline_cases c JOIN offline_grants g ON g.code=c.grant
            JOIN trips t ON t.code=c.trip
            WHERE {' AND '.join(where)} AND c.grant>? ORDER BY c.grant LIMIT ?""",
        (*params, after, limit + 1),
    ).fetchall()
    items = []
    for row in rows[:limit]:
        grant = cx.execute("SELECT * FROM offline_grants WHERE code=?", (row["grant"],)).fetchone()
        item = {
            "grant": row["grant"], "trip": row["trip"], "stage": row["stage"],
            "state": row["state"], "reason": row["reason"],
            "detail": json.loads(row["detail"]) if row["detail"] else {},
            "site_at": row["site_at"], "adjudicated_at": row["adjudicated_at"],
            "receipt_seq": row["receipt_seq"],
            "registered_at": grant["registered_at"] if grant else None,
            "window_end": grant["window_end"] if grant else None,
        }
        items.append(item)
    return {"items": items, "next_after": items[-1]["grant"] if len(rows) > limit else None}


def view(cx, now, who, data):
    obj(data, required=("grant",))
    grant = load_grant(cx, data["grant"])
    allowed, trip = visible(cx, who, grant)
    if not allowed:
        missing()
    result = {
        "grant": grant_projection(cx, grant),
        "trip_summary": orders.summary(trip),
        "statements": [],
        "case": None,
        "receipt": None,
    }
    for row in cx.execute(
        "SELECT * FROM offline_statements WHERE grant=? ORDER BY side", (grant["code"],),
    ).fetchall():
        item = {
            "side": row["side"], "badge": row["badge"], "worker": row["worker"],
            "site_at": row["site_at"], "received_at": row["received_at"],
            "last_received_at": row["last_received_at"], "report_count": row["report_count"],
        }
        if who.role == "auditor":
            item["proof"] = row["proof"]
            item["statement"] = json.loads(row["statement"])
        result["statements"].append(item)
    case = cx.execute("SELECT * FROM offline_cases WHERE grant=?", (grant["code"],)).fetchone()
    if case is not None:
        result["case"] = {
            "state": case["state"], "reason": case["reason"],
            "detail": json.loads(case["detail"]) if case["detail"] else {},
            "first_site_at": case["first_site_at"], "second_site_at": case["second_site_at"],
            "site_at": case["site_at"],
            "first_received_at": case["first_received_at"],
            "second_received_at": case["second_received_at"],
            "adjudicated_at": case["adjudicated_at"], "receipt_seq": case["receipt_seq"],
        }
        if case["receipt_seq"] is not None:
            receipt_row = cx.execute(
                "SELECT * FROM custody_receipts WHERE seq=?", (case["receipt_seq"],),
            ).fetchone()
            if receipt_row is not None:
                result["receipt"] = receipts.render(receipt_row, who)
    return result
