"""交接台终端的限时离线签认：本机独占保存现场声明，恢复后上报与查阅。

本机库只保存操作者自己设备的签名声明和中心返回的裁决状态；它永远不会
把“已现场签认”改写为“中心已变更照护责任”。责任是否承接由中心裁决。
"""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import time

from .client import Client
from .contract import (
    Fault, clash, compact, identifier, integer, missing, obj, parse, reject,
)
from .credentials import files
from .offline import core
from .terminal_queue import ensure_private

SCHEMA = """
CREATE TABLE IF NOT EXISTS offline_records(
    id TEXT PRIMARY KEY,
    grant TEXT NOT NULL,
    trip TEXT NOT NULL,
    stage TEXT NOT NULL,
    badge TEXT NOT NULL,
    worker TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('first','second')),
    site_at INTEGER NOT NULL,
    statement TEXT NOT NULL,
    proof TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('signed','sent','accepted','review','refused')),
    outcome TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    changed_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS offline_record_badge_state ON offline_records(badge,state,created_at);
"""

# 只有尚未成功送达（或连接类暂时失败后回到 signed）的记录才自动重发；
# 已被中心接收的声明靠服务端按 (授权,侧) 幂等，不必反复上报。
REPORTABLE_STATES = ("signed",)


class OfflineStore:
    """每个终端设备一个独占本机库，记录编号同时作为上报请求编号。"""

    def __init__(self, path, clock=time.time):
        self.path = Path(path).absolute()
        self.clock = clock
        ensure_private(self.path)
        with closing(self.connect()) as cx:
            cx.executescript(SCHEMA)

    def connect(self):
        cx = sqlite3.connect(
            f"{self.path.as_uri()}?mode=rw", uri=True, isolation_level=None, timeout=2,
        )
        cx.row_factory = sqlite3.Row
        return cx

    def now(self):
        return integer(int(self.clock()), "本机时间")

    def save_signing(self, badge, package, *, site_at=None, record_id=None):
        package = validate_package(package)
        fact = package["fact"]
        if core.fact_digest(fact) != package["fact_digest"]:
            reject("offline_grant_tampered", "离线资格包的事实摘要不一致")
        if badge.code == package["first"]["badge"] and badge.worker == package["first"]["worker"]:
            side = "first"
        elif badge.code == package["second"]["badge"] and badge.worker == package["second"]["worker"]:
            side = "second"
        else:
            reject("offline_badge_not_designated", "本设备不在该离线资格指定的两名操作者之列", 403)

        stamp = self.now()
        moment = integer(site_at if site_at is not None else stamp, "现场时刻")
        if not 0 < moment <= 4_102_444_800:
            reject("invalid_number", "现场时刻不在允许区间")
        statement = core.statement_object(fact, badge.code, badge.worker, moment)
        proof = core.sign_proof(badge.key, statement)
        record_id = record_id or "rec-" + secrets.token_hex(12)
        identifier(record_id, "本机记录编号")
        encoded = compact(statement)
        with closing(self.connect()) as cx:
            prior = cx.execute("SELECT * FROM offline_records WHERE id=?", (record_id,)).fetchone()
            if prior is not None:
                if prior["statement"] != encoded or prior["proof"] != proof:
                    clash("offline_record_duplicate", "该本机记录编号已用于不同的现场声明")
                return summary(prior)
            cx.execute("BEGIN IMMEDIATE")
            try:
                cx.execute(
                    """INSERT INTO offline_records(id,grant,trip,stage,badge,worker,side,site_at,
                                                  statement,proof,state,attempts,created_at,changed_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?, 'signed',0,?,?)""",
                    (record_id, package["grant"], package["trip"], package["stage"],
                     badge.code, badge.worker, side, moment, encoded, proof, stamp, stamp),
                )
                cx.commit()
            except Exception:
                cx.rollback()
                raise
            row = cx.execute("SELECT * FROM offline_records WHERE id=?", (record_id,)).fetchone()
        return summary(row)

    def get(self, record_id, badge):
        record_id = identifier(record_id, "记录编号")
        with closing(self.connect()) as cx:
            row = cx.execute(
                "SELECT * FROM offline_records WHERE id=? AND badge=?", (record_id, badge.code),
            ).fetchone()
        if row is None:
            missing()
        return row

    def list(self, badge, maximum):
        maximum = integer(maximum, "页长", low=1, high=80)
        with closing(self.connect()) as cx:
            rows = cx.execute(
                "SELECT * FROM offline_records WHERE badge=? ORDER BY created_at DESC,id LIMIT ?",
                (badge.code, maximum),
            ).fetchall()
        return {"items": [summary(row, include_outcome=True) for row in rows]}

    def reportable(self, badge):
        with closing(self.connect()) as cx:
            return cx.execute(
                f"""SELECT * FROM offline_records WHERE badge=?
                   AND state IN ({",".join("?" for _ in REPORTABLE_STATES)})
                   ORDER BY created_at,id""",
                (badge.code, *REPORTABLE_STATES),
            ).fetchall()

    def mark(self, record_id, badge, state, outcome):
        with closing(self.connect()) as cx:
            cx.execute("BEGIN IMMEDIATE")
            try:
                cx.execute(
                    """UPDATE offline_records SET state=?,outcome=?,attempts=attempts+1,changed_at=?
                       WHERE id=? AND badge=?""",
                    (state, compact(outcome) if outcome is not None else None,
                     self.now(), record_id, badge.code),
                )
                cx.commit()
            except Exception:
                cx.rollback()
                raise
            row = cx.execute("SELECT * FROM offline_records WHERE id=? AND badge=?",
                             (record_id, badge.code)).fetchone()
        return summary(row, include_outcome=True)

    def report_all(self, client, limit=15):
        items = []
        badge = client.badge
        for row in self.reportable(badge)[:integer(limit, "上报条数", low=1, high=80)]:
            envelope = envelope_from_row(row)
            body = {"grant": row["grant"], "records": [envelope]}
            try:
                result = client.execute("report-offline", row["id"], body)
            except Fault as exc:
                data = {"code": exc.code, "message": exc.message}
                if exc.status >= 500 or exc.status in {401, 429, 503}:
                    items.append(self.mark(row["id"], badge, "signed", data))
                    break
                items.append(self.mark(row["id"], badge, "refused", data))
            else:
                terminal_state = {
                    "accepted": "accepted", "review": "review", "awaiting": "sent",
                }.get(result.get("state"), "sent")
                items.append(self.mark(row["id"], badge, terminal_state, result))
        return {"items": items}


def validate_package(package):
    if not isinstance(package, dict):
        reject("invalid_fields", "离线资格包须为对象")
    obj(package, required=(
        "grant", "trip", "stage", "plan", "patient_alias", "window_start", "window_end",
        "registered_at", "trip_version", "fact", "fact_digest", "first", "second",
    ))
    if not isinstance(package["fact"], dict):
        reject("invalid_fields", "离线资格包缺少规范事实")
    for side in ("first", "second"):
        party = package[side]
        if not isinstance(party, dict) or not {"worker", "badge"} <= party.keys():
            reject("invalid_fields", "离线资格包的操作者信息不完整")
    return package


def envelope_from_row(row):
    statement = json.loads(row["statement"])
    return dict(statement, proof=row["proof"])


def submit_records(client, request_id, grant, records):
    """以当前在线设备身份中继一份或多份离线证明（如另一台设备已停用）。"""
    identifier(request_id, "请求编号")
    identifier(grant, "离线资格编号")
    if not isinstance(records, list) or not 1 <= len(records) <= 2:
        reject("invalid_fields", "中继上报须包含一至两份记录")
    return client.execute("report-offline", request_id, {"grant": grant, "records": records})


def summary(row, include_outcome=False):
    result = {
        key: row[key] for key in (
            "id", "grant", "trip", "stage", "badge", "worker", "side", "site_at",
            "state", "attempts", "created_at", "changed_at",
        )
    }
    if include_outcome and row["outcome"] is not None:
        result["outcome"] = json.loads(row["outcome"])
    return result


def parser():
    root = argparse.ArgumentParser(description="终端限时离线签认与上报")
    root.add_argument("--badge", required=True, type=Path, help="本设备凭据文件")
    root.add_argument("--store", required=True, type=Path, help="本机独占离线记录库")
    root.add_argument("--port", type=int, default=8061)
    modes = root.add_subparsers(dest="mode", required=True)

    sign = modes.add_parser("sign", help="在本机保存一次现场双边签认中的本方声明")
    sign.add_argument("--grant", required=True, type=Path, help="登记员下发的离线资格包 JSON")
    sign.add_argument("--site-at", type=int, help="合成/校时用现场时刻（Unix 秒），默认本机时钟")
    sign.add_argument("--record-id", help="自定义本机记录编号（同时用于上报幂等）")

    listing = modes.add_parser("list", help="列出本机保存的离线签认")
    listing.add_argument("--limit", type=int, default=30)

    status = modes.add_parser("status", help="查看一条本机记录的中心裁决状态")
    status.add_argument("record_id")

    report = modes.add_parser("report", help="恢复连接后上报本机待发离线声明")
    report.add_argument("--limit", type=int, default=15)

    lookup = modes.add_parser("lookup", help="受限查阅离线登记、裁决案件或单份资格")
    lookup.add_argument("--what", required=True, choices=("grants", "cases", "view"))
    lookup.add_argument("--grant")
    lookup.add_argument("--trip")
    lookup.add_argument("--stage", choices=core.STAGES)
    lookup.add_argument("--state")
    lookup.add_argument("--limit", type=int, default=30)
    return root


def execute(args):
    badge = files.read_badge(args.badge)
    store = OfflineStore(args.store)
    if args.mode == "sign":
        raw = files.read_path(args.grant, private=False, maximum=1_048_576)
        package = parse(raw)
        return store.save_signing(
            badge, package, site_at=args.site_at, record_id=args.record_id,
        )
    if args.mode == "list":
        return store.list(badge, args.limit)
    if args.mode == "status":
        row = store.get(args.record_id, badge)
        return summary(row, include_outcome=True)
    if args.mode == "report":
        return store.report_all(Client(args.port, badge), args.limit)
    client = Client(args.port, badge)
    request_id = "offline-query-" + secrets.token_hex(12)
    if args.what == "grants":
        body = {key: value for key, value in (
            ("trip", args.trip), ("stage", args.stage), ("state", args.state), ("limit", args.limit),
        ) if value is not None}
        return client.execute("list-offline-grants", request_id, body)
    if args.what == "cases":
        body = {key: value for key, value in (
            ("trip", args.trip), ("state", args.state), ("limit", args.limit),
        ) if value is not None}
        return client.execute("list-offline-cases", request_id, body)
    if not args.grant:
        reject("invalid_fields", "查阅单份离线资格须提供 --grant")
    return client.execute("view-offline", request_id, {"grant": args.grant})


def main(argv=None):
    args = parser().parse_args(argv)
    os.umask(0o077)
    try:
        print(compact(execute(args)))
        return 0
    except Fault as exc:
        print(compact({"error": {"code": exc.code, "message": exc.message}}), file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, UnicodeError) as exc:
        print(f"本机离线终端异常（{type(exc).__name__}）", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
