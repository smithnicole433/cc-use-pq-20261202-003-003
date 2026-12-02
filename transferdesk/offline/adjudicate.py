"""接收离线双边记录并按现场资格、时间与既有交接裁决。

中心同时持有四个时间概念：登记时刻 ``registered_at``（当前登记版本的
建立时间）、终端自报现场时刻 ``site_at``、中心收到上报时刻
``received_at`` 和承接责任的中心确认时刻 ``adjudicated_at/transferred_at``。

只有两份设备证明对应同一份登记事实、各自现场时刻落在事前约定期限内、
且登记后到现场完成前没有生效的停用/派遣变化、期间也没有另一份合法交接
时，才把责任承接写入冻结回执。其余迟到材料进入待复核记录，既有照护事实
保持不变。同一授权重复上报只产生一份最终回执。
"""

import json
import sqlite3

from ..contract import (
    clash, compact, hex_digest, identifier, integer, obj, patient_handle, reject,
)
from ..credentials import proof
from ..evidence import ledger, receipts
from ..transfers import custody, orders
from . import core
from .grants import load as load_grant

# 裁决原因码同时作为待复核记录的稳定分类，供受限查阅和值班说明使用。
REASON_WINDOW = "site_time_unconfirmed"
REASON_EXISTING = "handoff_already_recorded"
REASON_DISPATCH_CHANGED = "dispatch_changed_before_site"
REASON_DISPATCH_SUSPENDED = "dispatch_suspended_before_site"
REASON_DISPATCH_CLOSED = "dispatch_closed_before_site"
REASON_AMENDED = "request_amended_before_site"
REASON_CANCELED = "trip_canceled_before_site"
REASON_BADGE_RETIRED = "device_retired_before_site"
REASON_WORKER_DISABLED = "operator_deactivated_before_site"
REASON_CERT_REVOKED = "qualification_revoked_before_site"
REASON_STATE_CONFLICT = "center_state_conflict"
REASON_GRANT_INACTIVE = "offline_grant_inactive"

LIFECYCLE_ACTIONS = {
    "plan_assigned": REASON_DISPATCH_CHANGED,
    "plan_refreshed": REASON_DISPATCH_CHANGED,
    "plan_released": REASON_DISPATCH_SUSPENDED,
    "qualification_hold": REASON_DISPATCH_SUSPENDED,
    "request_amended": REASON_AMENDED,
    "carrier_unassigned": REASON_AMENDED,
    "trip_canceled": REASON_CANCELED,
}


def report(cx, now, identity, data, master):
    obj(data, required=("grant", "records"))
    grant = load_grant(cx, data["grant"])
    records = data["records"]
    if not isinstance(records, list) or not 1 <= len(records) <= 2:
        reject("invalid_fields", "每次上报须包含一至两份离线签认记录")
    if not all(isinstance(item, dict) for item in records):
        reject("invalid_fields", "离线记录须为对象")
    if (identity.badge not in (grant["first_badge"], grant["second_badge"])
            and identity.worker != grant["registrar"]):
        reject("forbidden", "只能由登记的两台设备或登记员上报离线记录", 403)

    cx.execute(
        """INSERT INTO offline_cases(grant,trip,stage,fact_digest,state,updated_at)
           VALUES(?,?,?,?,'awaiting',?) ON CONFLICT(grant) DO NOTHING""",
        (grant["code"], grant["trip"], grant["stage"], grant["fact_digest"], now),
    )
    for envelope in records:
        ingest(cx, master, grant, envelope, now)
    return evaluate(cx, now, grant, identity)


def parse_envelope(envelope):
    required = list(core.RECORD_KEYS)
    obj(envelope, required=required)
    identifier(envelope["grant"], "离线资格编号")
    identifier(envelope["trip"], "行程编号")
    if envelope["stage"] not in core.STAGES:
        reject("invalid_choice", "交接阶段不在允许范围内")
    identifier(envelope["plan"], "派遣编号")
    # 患者代号仍须符合全局句柄规则，防止把任意文本签入事实。
    patient_handle(envelope["patient_alias"])
    integer(envelope["window_start"], "约定期起")
    integer(envelope["window_end"], "约定期止")
    integer(envelope["registered_at"], "登记时刻")
    integer(envelope["trip_version"], "登记版本", low=1)
    identifier(envelope["badge"], "设备编号")
    identifier(envelope["worker"], "人员编号")
    site_at = integer(envelope["site_at"], "现场时刻")
    hex_digest(envelope["proof"])
    if not envelope["window_start"] < envelope["window_end"]:
        reject("invalid_period", "约定期限须为半开区间")
    return site_at


def ingest(cx, master, grant, envelope, now):
    site_at = parse_envelope(envelope)
    fact = {key: envelope[key] for key in core.FACT_KEYS}
    if core.fact_digest(fact) != grant["fact_digest"]:
        # 另一行程、另一阶段或另一派遣的凭据无法对应本次登记事实。
        reject("offline_fact_mismatch", "离线证明对应的交接事实与登记资格不一致")
    if envelope["badge"] == grant["first_badge"] and envelope["worker"] == grant["first_worker"]:
        side, epoch = "first", grant["first_epoch"]
    elif envelope["badge"] == grant["second_badge"] and envelope["worker"] == grant["second_worker"]:
        side, epoch = "second", grant["second_epoch"]
    else:
        reject("offline_badge_not_designated", "该证明不是本离线资格指定的设备身份")

    statement = {key: envelope[key] for key in core.STATEMENT_KEYS}
    key = proof.secret_for(master, envelope["badge"], envelope["worker"], epoch)
    if not core.verify_proof(key, statement, envelope["proof"]):
        reject("offline_proof_invalid", "离线设备证明未通过核验")

    encoded = compact(statement)
    prior = cx.execute(
        "SELECT statement FROM offline_statements WHERE grant=? AND side=?",
        (grant["code"], side),
    ).fetchone()
    if prior is not None:
        if prior["statement"] != encoded:
            clash("offline_statement_conflict", "同一侧设备提交了不同的现场事实")
        cx.execute(
            """UPDATE offline_statements SET last_received_at=?, report_count=report_count+1
               WHERE grant=? AND side=?""",
            (now, grant["code"], side),
        )
        return side
    cx.execute(
        """INSERT INTO offline_statements(grant,side,badge,worker,site_at,statement,proof,
                                         received_at,last_received_at,report_count)
           VALUES(?,?,?,?,?,?,?,?,?,1)""",
        (grant["code"], side, envelope["badge"], envelope["worker"], site_at, encoded,
         envelope["proof"], now, now),
    )
    return side


def statements_by_side(cx, grant):
    rows = cx.execute(
        "SELECT * FROM offline_statements WHERE grant=? ORDER BY side", (grant["code"],),
    ).fetchall()
    return {row["side"]: row for row in rows}


def case_row(cx, grant):
    return cx.execute("SELECT * FROM offline_cases WHERE grant=?", (grant["code"],)).fetchone()


def status_payload(grant, case, sides, *, state, reason=None, detail=None, receipt=None):
    payload = {
        "grant": grant["code"], "trip": grant["trip"], "stage": grant["stage"],
        "state": state,
        "registered_at": grant["registered_at"],
        "window_start": grant["window_start"], "window_end": grant["window_end"],
        "received_sides": sorted(sides),
    }
    if case is not None:
        payload["site_at"] = case["site_at"]
        payload["adjudicated_at"] = case["adjudicated_at"]
    if reason is not None:
        payload["reason"] = reason
    if detail is not None:
        payload["detail"] = detail
    if receipt is not None:
        payload["receipt"] = receipt
    return payload


def evaluate(cx, now, grant, identity):
    sides = statements_by_side(cx, grant)
    case = case_row(cx, grant)
    received_times = {
        "first": sides["first"]["received_at"] if "first" in sides else None,
        "second": sides["second"]["received_at"] if "second" in sides else None,
    }
    if len(sides) < 2:
        cx.execute(
            """UPDATE offline_cases SET state='awaiting',first_received_at=?,second_received_at=?,
                   updated_at=? WHERE grant=?""",
            (received_times["first"], received_times["second"], now, grant["code"]),
        )
        return status_payload(grant, case_row(cx, grant), sides, state="awaiting")

    first, second = sides["first"], sides["second"]
    site_at = max(first["site_at"], second["site_at"])
    cx.execute(
        """UPDATE offline_cases SET first_site_at=?,second_site_at=?,site_at=?,
               first_received_at=?,second_received_at=?,updated_at=? WHERE grant=?""",
        (first["site_at"], second["site_at"], site_at,
         first["received_at"], second["received_at"], now, grant["code"]),
    )
    case = case_row(cx, grant)

    if case["state"] == "accepted" and case["receipt_seq"] is not None:
        receipt_row = cx.execute(
            "SELECT * FROM custody_receipts WHERE seq=?", (case["receipt_seq"],),
        ).fetchone()
        return status_payload(
            grant, case, sides, state="accepted",
            receipt=receipts.render(receipt_row, identity) if receipt_row else None,
        )
    if case["state"] == "review":
        detail = json.loads(case["detail"]) if case["detail"] else {}
        receipt_row = None
        if case["receipt_seq"] is not None:
            receipt_row = cx.execute(
                "SELECT * FROM custody_receipts WHERE seq=?", (case["receipt_seq"],),
            ).fetchone()
        return status_payload(
            grant, case, sides, state="review", reason=case["reason"], detail=detail,
            receipt=receipts.render(receipt_row, identity) if receipt_row else None,
        )

    blocker = find_blocker(cx, grant, first, second, site_at)
    if blocker is not None:
        reason, detail = blocker
        mark_review(cx, now, grant, reason, detail, site_at)
        return status_payload(grant, case_row(cx, grant), sides, state="review",
                              reason=reason, detail=detail)

    try:
        receipt_row = accept(cx, now, grant, site_at, identity)
    except sqlite3.IntegrityError:
        # 并发竞争下另一事务已为同一行程阶段写入回执：本次材料转为待复核。
        existing = cx.execute(
            "SELECT * FROM custody_receipts WHERE trip=? AND stage=?",
            (grant["trip"], grant["stage"]),
        ).fetchone()
        detail = {"receipt_seq": existing["seq"] if existing else None,
                  "source": existing["source"] if existing else None,
                  "transferred_at": existing["transferred_at"] if existing else None}
        mark_review(cx, now, grant, REASON_EXISTING, detail, site_at)
        return status_payload(grant, case_row(cx, grant), sides, state="review",
                              reason=REASON_EXISTING, detail=detail)
    return status_payload(grant, case_row(cx, grant), sides, state="accepted",
                          receipt=receipts.render(receipt_row, identity))


def find_blocker(cx, grant, first, second, site_at):
    # 1) 终端自报时间必须能由事前登记的约定期限确认有效。
    for side, row in (("first", first), ("second", second)):
        if not (grant["window_start"] <= row["site_at"] < grant["window_end"]):
            return REASON_WINDOW, {
                "side": side, "site_at": row["site_at"],
                "window_start": grant["window_start"], "window_end": grant["window_end"],
            }

    # 2) 同一行程阶段已有任何冻结回执（在线或另一份离线）。
    existing = cx.execute(
        "SELECT seq,source,offline_grant,transferred_at FROM custody_receipts WHERE trip=? AND stage=?",
        (grant["trip"], grant["stage"]),
    ).fetchone()
    if existing is not None and existing["offline_grant"] != grant["code"]:
        return REASON_EXISTING, {
            "receipt_seq": existing["seq"], "source": existing["source"],
            "transferred_at": existing["transferred_at"],
        }

    if grant["state"] != "active":
        return REASON_GRANT_INACTIVE, {"grant_state": grant["state"]}

    # 3) 登记之后、现场完成之前生效的行程/派遣变化（以中心事件时刻对照现场时刻）。
    events = cx.execute(
        """SELECT action,at,subject,facts FROM events
           WHERE trip=? AND at>? AND at<=? AND action IN ({})
           ORDER BY at,seq""".format(",".join("?" for _ in LIFECYCLE_ACTIONS)),
        (grant["trip"], grant["registered_at"], site_at, *LIFECYCLE_ACTIONS),
    ).fetchall()
    for event in events:
        return LIFECYCLE_ACTIONS[event["action"]], {
            "change_at": event["at"], "event": event["action"],
            "subject": event["subject"],
        }

    plan = cx.execute("SELECT closed_at,close_reason FROM plans WHERE code=?",
                      (grant["plan"],)).fetchone()
    if plan is not None and plan["closed_at"] is not None \
            and grant["registered_at"] < plan["closed_at"] <= site_at:
        return REASON_DISPATCH_CLOSED, {
            "change_at": plan["closed_at"], "plan": grant["plan"],
            "close_reason": plan["close_reason"],
        }

    # 4) 两台登记设备在现场完成前被停用（吊销设备或人员/机构停用）。
    for side in core.SIDES:
        badge_code = grant[f"{side}_badge"]
        badge = cx.execute("SELECT withdrawn FROM badges WHERE code=?", (badge_code,)).fetchone()
        if badge is not None and badge["withdrawn"] is not None \
                and grant["registered_at"] < badge["withdrawn"] <= site_at:
            return REASON_BADGE_RETIRED, {
                "side": side, "badge": badge_code, "change_at": badge["withdrawn"],
            }

        worker_code = grant[f"{side}_worker"]
        blocker = latest_status_change(cx, worker_code, grant, site_at, kind="worker")
        if blocker is not None:
            return REASON_WORKER_DISABLED, {"side": side, "worker": worker_code, **blocker}
        worker = cx.execute("SELECT employer FROM workers WHERE code=?", (worker_code,)).fetchone()
        if worker is not None:
            blocker = latest_status_change(cx, worker["employer"], grant, site_at, kind="employer")
            if blocker is not None:
                return REASON_WORKER_DISABLED, {
                    "side": side, "employer": worker["employer"], **blocker,
                }

        certificate = grant[f"{side}_certificate"]
        cert = cx.execute("SELECT revoked FROM worker_certificates WHERE code=?",
                          (certificate,)).fetchone()
        if cert is not None and cert["revoked"] is not None \
                and grant["registered_at"] < cert["revoked"] <= site_at:
            return REASON_CERT_REVOKED, {
                "side": side, "certificate": certificate, "change_at": cert["revoked"],
            }

    # 5) 登记派遣中的车辆在现场前被停用或资格撤销。
    vehicle = cx.execute(
        "SELECT p.vehicle,p.vehicle_certificate,v.enabled FROM plans p JOIN vehicles v ON v.code=p.vehicle WHERE p.code=?",
        (grant["plan"],),
    ).fetchone()
    if vehicle is not None:
        blocker = latest_status_change(cx, vehicle["vehicle"], grant, site_at, kind="vehicle")
        if blocker is not None:
            return REASON_WORKER_DISABLED, {"vehicle": vehicle["vehicle"], **blocker}
        cert = cx.execute("SELECT revoked FROM vehicle_certificates WHERE code=?",
                          (vehicle["vehicle_certificate"],)).fetchone()
        if cert is not None and cert["revoked"] is not None \
                and grant["registered_at"] < cert["revoked"] <= site_at:
            return REASON_CERT_REVOKED, {
                "vehicle_certificate": vehicle["vehicle_certificate"],
                "change_at": cert["revoked"],
            }

    # 6) 当前中心行程状态与本阶段承接不相容（例如登记后行程已取消且事件时刻
    #    晚于现场时刻的边界情形），不强行改写中心责任。
    trip = orders.fetch(cx, grant["trip"])
    expected_stage = "ready" if grant["stage"] == "pickup" else "in_care"
    if trip["stage"] in {"canceled", "requested"} and trip["stage"] != expected_stage:
        return REASON_STATE_CONFLICT, {"stage": trip["stage"], "version": trip["version"]}
    return None


def latest_status_change(cx, subject, grant, site_at, *, kind):
    """取登记后至现场时刻之间最后一次名册启停事件；最后状态为停用才拦截。"""
    rows = cx.execute(
        """SELECT at,facts FROM events WHERE action='roster_status' AND subject=?
           AND at>? AND at<=? ORDER BY at DESC,seq DESC LIMIT 1""",
        (subject, grant["registered_at"], site_at),
    ).fetchall()
    if not rows:
        return None
    facts = json.loads(rows[0]["facts"])
    if facts.get("kind") != kind or facts.get("enabled") is not False:
        return None
    return {"change_at": rows[0]["at"], "event": "roster_status"}


def mark_review(cx, now, grant, reason, detail, site_at):
    cx.execute(
        """UPDATE offline_cases SET state='review',reason=?,detail=?,adjudicated_at=?,updated_at=?
           WHERE grant=?""",
        (reason, compact(detail), now, now, grant["code"]),
    )
    trip = orders.fetch(cx, grant["trip"])
    ledger.append(
        cx, now, "offline_case_review", "registry", grant["code"], trip=grant["trip"],
        audience=custody.parties(trip, grant["stage"]),
        facts={"reason": reason, "site_at": site_at, "detail": detail},
    )


def accept(cx, now, grant, site_at, identity):
    trip = orders.fetch(cx, grant["trip"])
    if grant["stage"] == "pickup":
        new_stage, holder, second_worker = "in_care", trip["carrier"], grant["second_worker"]
    else:
        new_stage, holder, second_worker = "delivered", trip["destination"], grant["second_worker"]

    starter_org = cx.execute(
        "SELECT employer FROM workers WHERE code=?", (grant["first_worker"],),
    ).fetchone()["employer"]
    # 以授权编号作为补发的完成交接编号，使冻结回执、审计事件与既有对账规则
    # 能把离线事实与一份 completed 交接记录对应起来。
    cx.execute(
        """INSERT INTO ceremonies(code,trip,plan,stage,trip_version,starter,starter_org,starter_epoch,
                                  starter_badge,starter_certificate,counterpart,started_at,expires_at,
                                  state,changed_at,reason)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'completed',?,'offline_accepted')""",
        (grant["code"], trip["code"], grant["plan"], grant["stage"], grant["trip_version"],
         grant["first_worker"], starter_org, grant["first_epoch"], grant["first_badge"],
         grant["first_certificate"], grant["second_worker"], site_at, grant["window_end"], now),
    )
    receipt_row = receipts.record_offline(cx, now, grant, trip, holder, site_at)
    updated = cx.execute(
        """UPDATE trips SET stage=?,custody_org=?,custody_worker=?,changed_at=?,version=version+1
           WHERE code=? AND version=?""",
        (new_stage, holder, second_worker, now, trip["code"], trip["version"]),
    )
    if updated.rowcount != 1:
        raise sqlite3.IntegrityError("trip version moved during offline adjudication")
    if grant["stage"] == "arrival":
        orders.close_assignment(cx, now, trip, "delivered_offline")
    cx.execute("UPDATE offline_grants SET state='consumed' WHERE code=?", (grant["code"],))
    cx.execute(
        """UPDATE offline_cases SET state='accepted',reason=NULL,detail='{}',site_at=?,
               adjudicated_at=?,receipt_seq=?,updated_at=? WHERE grant=?""",
        (site_at, now, receipt_row["seq"], now, grant["code"]),
    )
    ledger.append(
        cx, now, "custody_transferred", second_worker, grant["code"], trip=trip["code"],
        audience=custody.parties(trip, grant["stage"]),
        facts={"kind": grant["stage"], "receipt": receipt_row["seq"], "source": "offline",
               "site_at": site_at, "grant": grant["code"], "to": holder},
    )
    return receipt_row
