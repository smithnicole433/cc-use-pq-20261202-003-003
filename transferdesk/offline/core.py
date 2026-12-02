"""离线现场事实的规范表示与设备证明。

终端只持有自己的设备密钥，中心持有主密钥并能按登记快照中的人员代次
重算同一密钥。证明覆盖同一份事实和终端自报现场时刻；时间是否有效由
中心对照事前登记的约定期限裁决，终端自身不得改变中心责任状态。
"""

import hashlib
import hmac

from ..contract import compact, fingerprint

SIGN_DOMAIN = "transferdesk/offline-sign/v1"
GRANT_DOMAIN = "transferdesk/offline-grant/v1"

# 登记时给出的离线办理期限上限；实际截止还受行程计划窗口约束。
OFFLINE_GRANT_TTL = 1800

# 一条双边记录包含的事实字段（登记版本与约定期限都绑定在事实上）。
FACT_KEYS = (
    "grant", "trip", "stage", "plan", "patient_alias",
    "window_start", "window_end", "registered_at", "trip_version",
)
STATEMENT_KEYS = FACT_KEYS + ("badge", "worker", "site_at")
RECORD_KEYS = STATEMENT_KEYS + ("proof",)

STAGES = ("pickup", "arrival")
SIDES = ("first", "second")


def build_fact(*, grant, trip, stage, plan, patient_alias,
               window_start, window_end, registered_at, trip_version):
    return {
        "grant": grant,
        "trip": trip,
        "stage": stage,
        "plan": plan,
        "patient_alias": patient_alias,
        "window_start": window_start,
        "window_end": window_end,
        "registered_at": registered_at,
        "trip_version": trip_version,
    }


def fact_digest(fact):
    return fingerprint(fact)


def fact_from_row(row):
    return {key: row[key] for key in FACT_KEYS}


def statement_object(fact, badge, worker, site_at):
    statement = dict(fact)
    statement["badge"] = badge
    statement["worker"] = worker
    statement["site_at"] = site_at
    return statement


def signing_message(statement):
    return f"{SIGN_DOMAIN}/{compact(statement)}".encode("utf-8")


def sign_proof(key, statement):
    """用设备文件中的对称密钥对规范声明计算 HMAC-SHA256。"""
    return hmac.new(key, signing_message(statement), hashlib.sha256).hexdigest()


def verify_proof(key, statement, proof):
    if not isinstance(proof, str):
        return False
    expected = sign_proof(key, statement)
    return hmac.compare_digest(expected, proof)


def grant_token(master, grant_code, fact_digest):
    """中心在登记包上的派生校验值（留作包完整性凭据，不替代数据库登记）。"""
    message = f"{GRANT_DOMAIN}/{grant_code}/{fact_digest}".encode("ascii")
    return hmac.new(master, message, hashlib.sha256).hexdigest()
