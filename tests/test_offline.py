"""限时离线签认：登记、本机保存、逆序/重复上报、在线竞争与中途停用。"""

import contextlib
import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Thread

from transferdesk.client import Client
from transferdesk.contract import Fault, compact
from transferdesk.credentials import files
from transferdesk.http_gateway import Server
from transferdesk.offline import core
from transferdesk.offline_terminal import OfflineStore, envelope_from_row, main as offline_main
from support import EPOCH, PATIENT, TRIP, Clock, Scenario


CODE_PICKUP = "off-pickup-main"


class OfflineFlow(Scenario):
    def register_pickup(self, code=CODE_PICKUP, *, who="ward-planner", version=None,
                         first="badge-ward-assister", second="badge-carrier-escort", trip=TRIP):
        version = self.ready_version if version is None else version
        body = {
            "trip": trip, "version": version, "grant": code, "kind": "pickup",
            "first_badge": first, "second_badge": second,
        }
        return self.act(who, "register-offline", body, "register-" + code)

    def register_arrival(self, code="off-arrival-main", *, who="carrier-desk", version=None):
        pickup = self.pickup()
        version = pickup["new_version"] if version is None else version
        body = {
            "trip": TRIP, "version": version, "grant": code, "kind": "arrival",
            "first_badge": "badge-carrier-escort", "second_badge": "badge-home-receiver",
        }
        return self.act(who, "register-offline", body, "register-" + code)

    def local_store(self, who):
        return OfflineStore(self.root / f"offline-{who}.sqlite3", Clock())

    def sign(self, store, who, package, site_at, record_id):
        return store.save_signing(
            self.badges[who], package, site_at=site_at, record_id=record_id,
        )

    def record_envelope(self, store, record_id, who):
        return envelope_from_row(store.get(record_id, self.badges[who]))

    def report(self, who, request_id, grant, envelopes):
        return self.act(
            who, "report-offline", {"grant": grant, "records": envelopes}, request_id,
        )

    def view_case(self, who, grant):
        return self.act(who, "view-offline", {"grant": grant}, "view-" + grant + "-" + who)

    def test_reverse_order_and_duplicates_make_one_receipt_with_two_times(self):
        ready = self.ready()
        self.ready_version = ready["version"]
        package = self.register_pickup()
        self.assertEqual(package["fact_digest"], core.fact_digest(package["fact"]))
        self.assertEqual(package["window_end"], min(EPOCH + 1800, EPOCH + 1200))

        ward_store = self.local_store("ward-assister")
        escort_store = self.local_store("carrier-escort")
        self.sign(ward_store, "ward-assister", package, EPOCH + 5, "ward-site-1")
        self.sign(escort_store, "carrier-escort", package, EPOCH + 3, "escort-site-1")
        ward_env = self.record_envelope(ward_store, "ward-site-1", "ward-assister")
        escort_env = self.record_envelope(escort_store, "escort-site-1", "carrier-escort")

        self.clock.advance(60)  # 中心收到上报时已经是联网后的较晚时刻

        # 第二侧（随车照护员）先上报：只到一份，案件等待另一半。
        first = self.report("carrier-escort", "rep-escort-1", CODE_PICKUP, [escort_env])
        self.assertEqual(first["state"], "awaiting")
        self.assertEqual(first["received_sides"], ["second"])
        # 同一请求编号的重试沿用原结果，不重复裁决。
        self.assertEqual(
            self.report("carrier-escort", "rep-escort-1", CODE_PICKUP, [escort_env]), first,
        )
        # 新请求编号重复上报同一份声明：只累加计数，仍等待另一侧。
        duplicate = self.report("carrier-escort", "rep-escort-dup", CODE_PICKUP, [escort_env])
        self.assertEqual(duplicate["state"], "awaiting")

        # 第一侧（病区）逆序后到：两份证明对应同一事实，承接责任。
        accepted = self.report("ward-assister", "rep-ward-1", CODE_PICKUP, [ward_env])
        self.assertEqual(accepted["state"], "accepted")
        receipt = accepted["receipt"]
        self.assertEqual(receipt["source"], "offline")
        self.assertEqual(receipt["offline_grant"], CODE_PICKUP)
        self.assertEqual(receipt["site_at"], EPOCH + 5)  # 双方较晚的现场时刻
        self.assertEqual(receipt["confirmed_at"], EPOCH + 60)  # 中心确认时刻
        self.assertEqual(receipt["transferred_at"], EPOCH + 60)
        self.assertEqual(receipt["to_employer"], "demo-carrier")

        # 任意重复（新请求编号、整批重发）都只返回同一份最终回执。
        again = self.report("ward-assister", "rep-ward-dup", CODE_PICKUP, [ward_env])
        self.assertEqual(again["state"], "accepted")
        self.assertEqual(again["receipt"]["seq"], receipt["seq"])
        batch = self.report("carrier-escort", "rep-batch-dup", CODE_PICKUP,
                            [escort_env, ward_env])
        self.assertEqual(batch["receipt"]["seq"], receipt["seq"])

        receipts = self.finder("facility-auditor")
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["seq"], receipt["seq"])
        self.assertEqual(receipts[0]["site_at"], EPOCH + 5)
        self.assertEqual(receipts[0]["confirmed_at"], EPOCH + 60)

        trip = self.inspect_trip("ward-planner")
        self.assertEqual(trip["stage"], "in_care")
        self.assertEqual(trip["custody_org"], "demo-carrier")
        self.assertEqual(trip["version"], ready["version"] + 1)

        detail = self.view_case("facility-auditor", CODE_PICKUP)
        self.assertEqual(detail["case"]["state"], "accepted")
        self.assertEqual({item["side"]: item["report_count"] for item in detail["statements"]},
                         {"first": 3, "second": 3})
        self.assertIn("proof", detail["statements"][0])
        self.assertEqual(self.act("carrier-auditor", "list-offline-cases", {}, "cases-open")["items"], [])
        accepted_cases = self.act(
            "carrier-auditor", "list-offline-cases", {"state": "accepted"}, "cases-accepted",
        )["items"]
        self.assertEqual([item["grant"] for item in accepted_cases], [CODE_PICKUP])
        grants = self.act("ward-planner", "list-offline-grants", {"trip": TRIP}, "grants-list")
        self.assertEqual(grants["items"][0]["code"], CODE_PICKUP)
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_arrival_offline_handoff_records_site_and_confirmation_times(self):
        package = self.register_arrival("off-arrival-1", who="carrier-desk")
        escort_store = self.local_store("carrier-escort")
        receiver_store = self.local_store("home-receiver")
        self.sign(escort_store, "carrier-escort", package, EPOCH + 20, "arr-esc")
        self.sign(receiver_store, "home-receiver", package, EPOCH + 22, "arr-rec")
        envs = [
            self.record_envelope(escort_store, "arr-esc", "carrier-escort"),
            self.record_envelope(receiver_store, "arr-rec", "home-receiver"),
        ]
        self.clock.advance(90)
        result = self.report("home-receiver", "arr-report", "off-arrival-1", envs)
        self.assertEqual(result["state"], "accepted")
        self.assertEqual(result["receipt"]["stage"], "arrival")
        self.assertEqual(result["receipt"]["to_employer"], "demo-home")
        self.assertEqual(result["receipt"]["site_at"], EPOCH + 22)
        self.assertEqual(result["receipt"]["confirmed_at"], EPOCH + 90)
        mine = self.finder("home-receiver")
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["source"], "offline")
        self.assertEqual(self.inspect_trip("home-receiver")["stage"], "delivered")
        self.fault("not_found", self.view_case, "other-auditor", "off-arrival-1")
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_foreign_trip_and_untargeted_device_credentials_cannot_be_used(self):
        self.ready_version = self.ready()["version"]
        package_a = self.register_pickup("off-a")

        # 另一行程使用备用人员与车辆（与主行程资源不重叠），同样走到 ready。
        self.new_trip("foreign-trip")
        foreign_version = self.assign(
            "foreign-trip", "plan-foreign", version=1,
            driver="backup-driver", escort="backup-escort", vehicle="alt-van",
        )["version"]
        self.affirm("backup-driver", "foreign-trip", "plan-foreign")
        foreign_ready = self.affirm("backup-escort", "foreign-trip", "plan-foreign")
        package_b = self.register_pickup(
            "off-b", version=foreign_ready["version"], trip="foreign-trip",
            first="badge-backup-ward", second="badge-backup-escort",
        )
        self.assertEqual(foreign_version, 2)

        store = self.local_store("ward-assister")
        # 未被指定的设备不能为本资格签认。
        self.fault("offline_badge_not_designated",
                   store.save_signing, self.badges["backup-ward"], package_a)

        ward_store_a = OfflineStore(self.root / "ward-a.sqlite3", Clock())
        self.sign(ward_store_a, "ward-assister", package_a, EPOCH + 2, "ward-a")
        env_a = self.record_envelope(ward_store_a, "ward-a", "ward-assister")

        backup_store_b = OfflineStore(self.root / "backup-b.sqlite3", Clock())
        self.sign(backup_store_b, "backup-ward", package_b, EPOCH + 2, "backup-b")
        env_b = self.record_envelope(backup_store_b, "backup-b", "backup-ward")

        # 另一行程的事实塞进本资格上报：事实摘要不符。
        self.fault("offline_fact_mismatch", self.report, "ward-assister",
                   "foreign-into-a", "off-a", [env_b])
        # 证明被篡改：HMAC 核验失败。
        tampered = dict(env_a, proof="0" * 64)
        self.fault("offline_proof_invalid", self.report, "ward-assister",
                   "tampered-proof", "off-a", [tampered])
        # 不存在的资格。
        self.fault("not_found", self.report, "ward-assister",
                   "missing-grant", "off-nowhere", [])

        # 有效第一侧声明先入库，案件等待第二侧。
        accepted_first = self.report("ward-assister", "ward-first-ok", "off-a", [env_a])
        self.assertEqual(accepted_first["state"], "awaiting")
        # 同一侧随后提交不同现场事实：冲突拒绝，不覆盖原声明。
        other_store = OfflineStore(self.root / "ward-c.sqlite3", Clock())
        self.sign(other_store, "ward-assister", package_a, EPOCH + 9, "ward-c")
        env_c = self.record_envelope(other_store, "ward-c", "ward-assister")
        self.fault("offline_statement_conflict", self.report, "ward-assister",
                   "ward-conflict", "off-a", [env_c])
        case = self.view_case("ward-planner", "off-a")
        self.assertEqual(case["case"]["state"], "awaiting")
        self.assertEqual([item["side"] for item in case["statements"]], ["first"])
        self.assertEqual(case["statements"][0]["site_at"], EPOCH + 2)
        self.assertEqual(self.inspect_trip()["stage"], "ready")
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_site_time_outside_registered_window_goes_to_review(self):
        self.ready_version = self.ready()["version"]
        package = self.register_pickup("off-window")
        ward_store = self.local_store("ward-assister")
        escort_store = self.local_store("carrier-escort")
        self.sign(ward_store, "ward-assister", package, EPOCH + 5000, "w-late")
        self.sign(escort_store, "carrier-escort", package, EPOCH + 5001, "e-late")
        envs = [
            self.record_envelope(ward_store, "w-late", "ward-assister"),
            self.record_envelope(escort_store, "e-late", "carrier-escort"),
        ]
        result = self.report("carrier-escort", "window-report", "off-window", envs)
        self.assertEqual(result["state"], "review")
        self.assertEqual(result["reason"], "site_time_unconfirmed")
        self.assertEqual(self.inspect_trip()["stage"], "ready")
        self.assertEqual(self.finder("facility-auditor"), [])
        cases = self.act("ward-planner", "list-offline-cases",
                         {"state": "review"}, "review-list-window")["items"]
        self.assertEqual(cases[0]["grant"], "off-window")
        self.assertEqual(cases[0]["reason"], "site_time_unconfirmed")
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_device_retired_before_site_leaves_late_material_in_review(self):
        self.ready_version = self.ready()["version"]
        package = self.register_pickup("off-dead-device")
        self.clock.advance(100)
        retired = self.gateway.retire_badge("badge-ward-assister")
        self.assertTrue(retired["changed"])

        ward_store = self.local_store("ward-assister")
        escort_store = self.local_store("carrier-escort")
        self.sign(ward_store, "ward-assister", package, EPOCH + 200, "w-dead")
        self.sign(escort_store, "carrier-escort", package, EPOCH + 201, "e-dead")
        envs = [
            self.record_envelope(ward_store, "w-dead", "ward-assister"),
            self.record_envelope(escort_store, "e-dead", "carrier-escort"),
        ]
        self.clock.advance(200)
        result = self.report("carrier-escort", "relay-dead-1", "off-dead-device", envs)
        self.assertEqual(result["state"], "review")
        self.assertEqual(result["reason"], "device_retired_before_site")
        self.assertEqual(result["detail"]["change_at"], EPOCH + 100)

        # 重复上报不改变复核结论，也不产生回执。
        repeated = self.report("carrier-escort", "relay-dead-2", "off-dead-device", envs)
        self.assertEqual(repeated["reason"], "device_retired_before_site")
        detail = self.view_case("facility-auditor", "off-dead-device")
        self.assertEqual(detail["case"]["state"], "review")
        self.assertEqual({i["side"]: i["report_count"] for i in detail["statements"]},
                         {"first": 2, "second": 2})
        self.assertEqual(self.inspect_trip()["stage"], "ready")
        self.assertEqual(self.inspect_trip()["custody_org"], "demo-facility")
        self.assertEqual(self.finder("facility-auditor"), [])
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_worker_disabled_before_site_goes_to_review(self):
        self.ready_version = self.ready()["version"]
        package = self.register_pickup("off-dead-worker")
        self.clock.advance(100)
        decision = self.gateway.enable("worker", "ward-assister", False)
        self.assertTrue(decision["changed"])
        ward_store = self.local_store("ward-assister")
        escort_store = self.local_store("carrier-escort")
        self.sign(ward_store, "ward-assister", package, EPOCH + 200, "w-off")
        self.sign(escort_store, "carrier-escort", package, EPOCH + 200, "e-off")
        envs = [
            self.record_envelope(ward_store, "w-off", "ward-assister"),
            self.record_envelope(escort_store, "e-off", "carrier-escort"),
        ]
        result = self.report("carrier-escort", "relay-worker", "off-dead-worker", envs)
        self.assertEqual(result["reason"], "operator_deactivated_before_site")
        self.assertEqual(self.inspect_trip()["stage"], "ready")
        self.assertEqual(self.finder("facility-auditor"), [])
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_dispatch_change_before_site_keeps_existing_care_fact(self):
        self.ready_version = self.ready()["version"]
        package = self.register_pickup("off-dispatch-change")
        self.clock.advance(100)
        gate = self.gateway.enable("vehicle", "demo-van", False)
        self.assertEqual(gate["affected_trips"], [TRIP])
        ward_store = self.local_store("ward-assister")
        escort_store = self.local_store("carrier-escort")
        self.sign(ward_store, "ward-assister", package, EPOCH + 200, "w-chg")
        self.sign(escort_store, "carrier-escort", package, EPOCH + 200, "e-chg")
        envs = [
            self.record_envelope(ward_store, "w-chg", "ward-assister"),
            self.record_envelope(escort_store, "e-chg", "carrier-escort"),
        ]
        result = self.report("carrier-escort", "relay-dispatch", "off-dispatch-change", envs)
        self.assertEqual(result["reason"], "dispatch_suspended_before_site")
        trip = self.inspect_trip("carrier-desk")
        self.assertEqual(trip["stage"], "requested")
        self.assertEqual(trip["custody_org"], "demo-facility")
        self.assertEqual(self.finder("facility-auditor"), [])
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_deactivation_after_site_completion_still_accepts_fact(self):
        self.ready_version = self.ready()["version"]
        package = self.register_pickup("off-dead-after")
        ward_store = self.local_store("ward-assister")
        escort_store = self.local_store("carrier-escort")
        self.sign(ward_store, "ward-assister", package, EPOCH + 10, "w-after")
        self.sign(escort_store, "carrier-escort", package, EPOCH + 12, "e-after")
        envs = [
            self.record_envelope(ward_store, "w-after", "ward-assister"),
            self.record_envelope(escort_store, "e-after", "carrier-escort"),
        ]
        # 现场签认之后中心才停用该操作者（人员代次变化，旧设备证明仍按登记快照核验）。
        self.clock.advance(50)
        self.assertTrue(self.gateway.enable("worker", "ward-assister", False)["changed"])
        self.clock.advance(30)
        result = self.report("carrier-escort", "relay-after", "off-dead-after", envs)
        self.assertEqual(result["state"], "accepted")
        self.assertEqual(result["receipt"]["site_at"], EPOCH + 12)
        self.assertEqual(result["receipt"]["confirmed_at"], EPOCH + 80)
        self.assertEqual(self.inspect_trip()["stage"], "in_care")
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_online_confirmation_wins_race_and_offline_material_waits_review(self):
        self.ready_version = self.ready()["version"]
        code = "off-race-online"
        package = self.register_pickup(code)
        ward_store = self.local_store("ward-assister")
        escort_store = self.local_store("carrier-escort")
        self.sign(ward_store, "ward-assister", package, EPOCH + 5, "w-race-o")
        self.sign(escort_store, "carrier-escort", package, EPOCH + 5, "e-race-o")
        envs = [
            self.record_envelope(ward_store, "w-race-o", "ward-assister"),
            self.record_envelope(escort_store, "e-race-o", "carrier-escort"),
        ]
        started = self.open("ward-assister", self.ready_version, "pickup", "race-online-ceremony")
        online = self.confirm("carrier-escort", started["ceremony"], "race-online-confirm")
        result = self.report("carrier-escort", "race-offline-report", code, envs)
        self.assertEqual(result["state"], "review")
        self.assertEqual(result["reason"], "handoff_already_recorded")
        self.assertEqual(result["detail"]["receipt_seq"], online["seq"])
        receipts = self.finder("facility-auditor")
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["source"], "online")
        self.assertEqual(self.view_case("facility-auditor", code)["case"]["state"], "review")
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_offline_report_wins_race_and_late_online_confirmation_is_rejected(self):
        self.ready_version = self.ready()["version"]
        code = "off-race-offline"
        package = self.register_pickup(code)
        ward_store = self.local_store("ward-assister")
        escort_store = self.local_store("carrier-escort")
        self.sign(ward_store, "ward-assister", package, EPOCH + 5, "w-race-f")
        self.sign(escort_store, "carrier-escort", package, EPOCH + 5, "e-race-f")
        envs = [
            self.record_envelope(ward_store, "w-race-f", "ward-assister"),
            self.record_envelope(escort_store, "e-race-f", "carrier-escort"),
        ]
        started = self.open("ward-assister", self.ready_version, "pickup", "race-offline-ceremony")
        result = self.report("carrier-escort", "race-offline-win", code, envs)
        self.assertEqual(result["state"], "accepted")
        self.fault("trip_changed", self.confirm, "carrier-escort", started["ceremony"],
                    "race-late-online-confirm")
        receipts = self.finder("facility-auditor")
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["source"], "offline")
        self.assertEqual(self.report("carrier-escort", "race-offline-again", code, envs)["receipt"]["seq"],
                         receipts[0]["seq"])
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_concurrent_online_confirm_and_offline_report_leave_one_receipt(self):
        self.ready_version = self.ready()["version"]
        code = "off-race-thread"
        package = self.register_pickup(code)
        ward_store = self.local_store("ward-assister")
        escort_store = self.local_store("carrier-escort")
        self.sign(ward_store, "ward-assister", package, EPOCH + 5, "w-thread")
        self.sign(escort_store, "carrier-escort", package, EPOCH + 5, "e-thread")
        envs = [
            self.record_envelope(ward_store, "w-thread", "ward-assister"),
            self.record_envelope(escort_store, "e-thread", "carrier-escort"),
        ]
        ceremony = "race-thread-ceremony"
        self.open("ward-assister", self.ready_version, "pickup", ceremony)
        barrier = Barrier(2)

        def online_attempt():
            signed = self.signed("carrier-escort", "confirm-custody", {
                "ceremony": ceremony, "patient_alias": PATIENT,
            }, "thread-online-confirm")
            barrier.wait(timeout=5)
            try:
                return self.gateway.command(signed)
            except Fault as exc:
                return {"error_code": exc.code}

        def offline_attempt():
            signed = self.signed("carrier-escort", "report-offline",
                                 {"grant": code, "records": envs}, "thread-offline-report")
            barrier.wait(timeout=5)
            try:
                return self.gateway.command(signed)
            except Fault as exc:
                return {"error_code": exc.code}

        with ThreadPoolExecutor(max_workers=2) as pool:
            online_result, offline_result = pool.map(lambda fn: fn(), (online_attempt, offline_attempt))

        receipts = self.finder("facility-auditor")
        self.assertEqual(len(receipts), 1)
        case = self.view_case("facility-auditor", code)["case"]
        if receipts[0]["source"] == "offline":
            # 离线裁决先提交：在线确认因行程版本前进被拒绝，只留一份离线回执。
            self.assertEqual(case["state"], "accepted")
            self.assertEqual(case["receipt_seq"], receipts[0]["seq"])
            self.assertEqual(online_result.get("error_code"), "trip_changed")
            self.assertNotIn("error_code", offline_result)
        else:
            # 在线确认先提交：离线材料转为待复核，既有在线回执保持有效。
            self.assertEqual(receipts[0]["source"], "online")
            self.assertEqual(case["state"], "review")
            self.assertEqual(case["reason"], "handoff_already_recorded")
            self.assertEqual(offline_result.get("state"), "review")
            self.assertNotIn("error_code", online_result)
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_local_store_file_is_private_and_records_persist_across_reopen(self):
        self.ready_version = self.ready()["version"]
        package = self.register_pickup("off-store-file")
        path = self.root / "terminal.sqlite3"
        store = OfflineStore(path, Clock())
        record = store.save_signing(
            self.badges["ward-assister"], package, site_at=EPOCH + 7, record_id="persist-1",
        )
        self.assertEqual(record["state"], "signed")
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        reopened = OfflineStore(path, Clock())
        row = reopened.get("persist-1", self.badges["ward-assister"])
        self.assertEqual(row["site_at"], EPOCH + 7)
        self.fault("not_found", reopened.get, "persist-1", self.badges["carrier-escort"])


class OfflineTerminalCli(Scenario):
    def setUp(self):
        super().setUp()
        self.server = Server(0, self.gateway)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        self.thread.start()
        self.addCleanup(self.close)
        self.port = self.server.server_port

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def write_badge_file(self, who, name):
        badge = self.badges[who]
        path = self.root / name
        files.save_badge(path, {
            "badge": badge.code, "worker": badge.worker,
            "key": badge.key.hex(), "valid_until": badge.valid_until,
        })
        return path

    def run_cli(self, *argv):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            rc = offline_main(list(argv))
        self.assertEqual(rc, 0, buffer.getvalue())
        return json.loads(buffer.getvalue())

    def test_cli_sign_list_report_and_lookup_over_real_loopback(self):
        self.ready_version = self.ready()["version"]
        planner = Client(self.port, self.badges["ward-planner"])
        package = planner.execute("register-offline", "cli-register", {
            "trip": TRIP, "version": self.ready_version, "grant": "off-cli-1",
            "kind": "pickup", "first_badge": "badge-ward-assister",
            "second_badge": "badge-carrier-escort",
        })
        grant_path = self.root / "grant.json"
        fd = os.open(grant_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(compact(package))

        ward_badge = self.write_badge_file("ward-assister", "ward.badge")
        escort_badge = self.write_badge_file("carrier-escort", "escort.badge")
        ward_store = self.root / "ward.offline.sqlite3"
        escort_store = self.root / "escort.offline.sqlite3"

        signed_ward = self.run_cli(
            "--badge", str(ward_badge), "--store", str(ward_store),
            "sign", "--grant", str(grant_path), "--site-at", str(EPOCH + 7),
            "--record-id", "cli-ward-rec",
        )
        self.assertEqual(signed_ward["side"], "first")
        signed_escort = self.run_cli(
            "--badge", str(escort_badge), "--store", str(escort_store),
            "sign", "--grant", str(grant_path), "--site-at", str(EPOCH + 9),
            "--record-id", "cli-esc-rec",
        )
        self.assertEqual(signed_escort["side"], "second")
        listed = self.run_cli(
            "--badge", str(ward_badge), "--store", str(ward_store), "list",
        )
        self.assertEqual([item["id"] for item in listed["items"]], ["cli-ward-rec"])
        status = self.run_cli(
            "--badge", str(ward_badge), "--store", str(ward_store), "status", "cli-ward-rec",
        )
        self.assertEqual(status["state"], "signed")

        self.clock.advance(60)
        ward_report = self.run_cli(
            "--badge", str(ward_badge), "--store", str(ward_store), "--port", str(self.port),
            "report",
        )
        self.assertEqual(ward_report["items"][0]["state"], "sent")  # 仅一侧，等待中心收齐
        escort_report = self.run_cli(
            "--badge", str(escort_badge), "--store", str(escort_store), "--port", str(self.port),
            "report",
        )
        item = escort_report["items"][0]
        self.assertEqual(item["state"], "accepted")
        self.assertEqual(item["outcome"]["receipt"]["source"], "offline")
        self.assertEqual(item["outcome"]["receipt"]["site_at"], EPOCH + 9)

        # 本机状态只反映中心裁决；再次上报没有待发项。
        again = self.run_cli(
            "--badge", str(escort_badge), "--store", str(escort_store), "--port", str(self.port),
            "report",
        )
        self.assertEqual(again["items"], [])
        cases = self.run_cli(
            "--badge", str(ward_badge), "--store", str(ward_store), "--port", str(self.port),
            "lookup", "--what", "cases", "--state", "accepted",
        )
        self.assertEqual([item["grant"] for item in cases["items"]], ["off-cli-1"])
        detail = self.run_cli(
            "--badge", str(ward_badge), "--store", str(ward_store), "--port", str(self.port),
            "lookup", "--what", "view", "--grant", "off-cli-1",
        )
        self.assertEqual(detail["case"]["state"], "accepted")
        self.assertTrue(self.gateway.inspect()["ok"])
