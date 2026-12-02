"""登记员联网时为指定行程、阶段和两台设备安排限时离线资格。"""

from ..contract import (
    clash, deny, identifier, missing, obj, reject, selection,
)
from ..credentials import proof, registry
from ..evidence import ledger
from ..transfers import custody, orders
from . import core

MAX_GRANT_WINDOW = core.OFFLINE_GRANT_TTL


def load(cx, code):
    row = cx.execute("SELECT * FROM offline_grants WHERE code=?", (identifier(code, "离线资格编号"),)).fetchone()
    if row is None:
        missing()
    return row


def authorize_registrar(identity, trip):
    if identity.role == "planner" and identity.employer == trip["sender"]:
        return
    if identity.role == "dispatcher" and identity.employer == trip["carrier"]:
        return
    deny("只有出发机构预约人或承运调度员可登记离线签认资格")


def check_designated_badge(cx, now, code, *, role, employer, worker=None):
    """登记时设备必须真实有效，且岗位、机构和派遣位置与该交接侧一致。"""
    row = proof.credential_state(cx, now, code)
    if row is None:
        clash("offline_badge_unavailable", "指定设备当前未通过身份或有效期核验", 409)
    if row["role"] != role or row["employer"] != employer:
        reject("offline_role_mismatch", "指定设备的岗位、机构或派遣身份与交接阶段不符", 403)
    if worker is not None and row["worker"] != worker:
        reject("offline_role_mismatch", "指定设备不是该阶段登记的交接对象", 403)
    return row


def worker_certificate_now(cx, now, worker):
    certificate = registry.current_certificate(cx, "worker", worker, now)
    if certificate is None or not registry.held_certificate(
        cx, "worker", certificate["code"], worker, now,
    ):
        clash("offline_qualification_missing", "指定操作者没有覆盖当下的有效资格", 409)
    return certificate["code"]


def register(cx, now, identity, data):
    obj(data, required=("trip", "version", "grant", "kind", "first_badge", "second_badge"))
    trip = orders.fetch(cx, data["trip"])
    orders.has_version(trip, data["version"])
    authorize_registrar(identity, trip)
    kind = selection(data["kind"], core.STAGES, "交接阶段")

    # 与在线交接相同的现场前置条件：阶段、暂缓、窗口、派遣资格和双确认。
    current = custody.ready(cx, now, trip, kind)

    code = identifier(data["grant"], "离线资格编号")
    first_badge = identifier(data["first_badge"], "第一台设备")
    second_badge = identifier(data["second_badge"], "第二台设备")
    if first_badge == second_badge:
        clash("offline_badge_pair", "两名操作者必须使用各自不同的设备身份")
    if cx.execute("SELECT 1 FROM offline_grants WHERE code=?", (code,)).fetchone():
        clash("offline_grant_exists", "此离线资格编号已登记")
    active = cx.execute(
        "SELECT code FROM offline_grants WHERE trip=? AND stage=? AND state='active' LIMIT 1",
        (trip["code"], kind),
    ).fetchone()
    if active is not None:
        clash("offline_grant_active", "该行程该阶段已有生效中的离线资格，需先完成上报或复核")

    first_row = check_designated_badge(
        cx, now, first_badge,
        role="ward" if kind == "pickup" else "escort",
        employer=trip["sender"] if kind == "pickup" else trip["carrier"],
        worker=None if kind == "pickup" else current["escort"],
    )
    second_row = check_designated_badge(
        cx, now, second_badge,
        role="escort" if kind == "pickup" else "receiver",
        employer=trip["carrier"] if kind == "pickup" else trip["destination"],
        worker=current["escort"] if kind == "pickup" else trip["receiver"],
    )

    if kind == "pickup":
        first_certificate = worker_certificate_now(cx, now, first_row["worker"])
        second_certificate = current["escort_certificate"]
        if not registry.held_certificate(cx, "worker", second_certificate, current["escort"], now):
            clash("offline_qualification_changed", "当前随车照护员的派遣资格已变化")
    else:
        first_certificate = current["escort_certificate"]
        if not registry.held_certificate(cx, "worker", first_certificate, current["escort"], now):
            clash("offline_qualification_changed", "当前随车照护员的派遣资格已变化")
        receiver = registry.worker_at(cx, trip["receiver"], now)
        if not registry.active_worker(receiver):
            clash("receiver_unqualified", "指定接收人已停用或机构不可用")
        second_certificate = worker_certificate_now(cx, now, second_row["worker"])

    window_start = now
    window_end = min(now + MAX_GRANT_WINDOW, trip["window_end"])
    if window_end <= window_start:
        clash("offline_window_unavailable", "行程计划窗口已不足以安排限时离线签认")

    fact = core.build_fact(
        grant=code, trip=trip["code"], stage=kind, plan=current["code"],
        patient_alias=trip["patient_alias"], window_start=window_start,
        window_end=window_end, registered_at=now, trip_version=trip["version"],
    )
    digest = core.fact_digest(fact)
    cx.execute(
        """INSERT INTO offline_grants(code,trip,stage,plan,trip_version,
              first_worker,first_badge,first_epoch,first_certificate,
              second_worker,second_badge,second_epoch,second_certificate,
              patient_alias,window_start,window_end,registered_at,registrar,state,fact_digest,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'active',?,?)""",
        (code, trip["code"], kind, current["code"], trip["version"],
         first_row["worker"], first_row["code"], first_row["epoch"], first_certificate,
         second_row["worker"], second_row["code"], second_row["epoch"], second_certificate,
         trip["patient_alias"], window_start, window_end, now, identity.worker, digest, now),
    )
    cx.execute(
        """INSERT INTO offline_cases(grant,trip,stage,fact_digest,state,updated_at)
           VALUES(?,?,?,?,'awaiting',?)""",
        (code, trip["code"], kind, digest, now),
    )
    ledger.append(
        cx, now, "offline_grant_registered", identity.worker, code, trip=trip["code"],
        audience=custody.parties(trip, kind),
        facts={"stage": kind, "plan": current["code"], "window_start": window_start,
               "window_end": window_end, "trip_version": trip["version"],
               "first_badge": first_badge, "second_badge": second_badge},
    )
    return render_package(cx, code, fact, digest, window_start, window_end)


def render_package(cx, code, fact, digest, window_start, window_end):
    grant = load(cx, code)
    return {
        "grant": code,
        "trip": grant["trip"],
        "stage": grant["stage"],
        "plan": grant["plan"],
        "trip_version": grant["trip_version"],
        "registered_at": grant["registered_at"],
        "window_start": window_start,
        "window_end": window_end,
        "patient_alias": grant["patient_alias"],
        "fact": fact,
        "fact_digest": digest,
        "first": {
            "worker": grant["first_worker"], "badge": grant["first_badge"],
            "epoch": grant["first_epoch"], "certificate": grant["first_certificate"],
            "side": "first",
        },
        "second": {
            "worker": grant["second_worker"], "badge": grant["second_badge"],
            "epoch": grant["second_epoch"], "certificate": grant["second_certificate"],
            "side": "second",
        },
    }
