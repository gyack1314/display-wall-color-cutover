"""拼接屏配置服务的领域规则测试。"""
import copy
import json
from pathlib import Path
import unittest

from acceptance_service import (
    AcceptanceService,
    COMPARABLE,
    MODE_MISMATCH,
    NO_READ,
    OFFLINE_UNCERTAIN,
    OVER_TOLERANCE,
    STALE,
    ServiceError,
    build_service,
)

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "inputs" / "site.json"
EVENTS = ROOT / "inputs" / "events.jsonl"


def service_without_replay():
    return AcceptanceService(json.loads(SITE.read_text(encoding="utf-8")))


class ReplayTraceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.service = build_service(SITE, EVENTS)

    def test_final_both_edges_comparable(self):
        report = self.service.report()
        self.assertEqual(report["edges"]["L/M"]["status"], COMPARABLE)
        self.assertEqual(report["edges"]["M/R"]["status"], COMPARABLE)
        self.assertEqual(report["edges"]["L/M"]["current_read"]["luts"], ["L2", "M3"])
        self.assertEqual(report["edges"]["M/R"]["current_read"]["luts"], ["M3", "R2"])

    def test_lut_slots_govern_staging(self):
        screens = self.service.screens
        # M 只有单槽，每次 load 都会淘汰旧留存，无法装备用表。
        self.assertEqual([x.lut for x in screens["M"].loaded], ["M3"])
        # L/R 双槽可保留备用表。
        self.assertEqual([x.lut for x in screens["L"].loaded], ["L1", "L2"])
        self.assertEqual([x.lut for x in screens["R"].loaded], ["R1", "R2"])

    def test_historical_view_with_at_time(self):
        at9 = self.service.at_time(9)
        for edge in ("L/M", "M/R"):
            self.assertEqual(at9.edge_report(edge)["status"], COMPARABLE)
        # L 在 20 激活 hdr 后、M 仍是 sdr：同白点旧证明不能签收新档边界。
        at21 = self.service.at_time(21)
        self.assertEqual(at21.edge_report("L/M")["status"], MODE_MISMATCH)
        self.assertEqual(at21.edge_report("M/R")["status"], COMPARABLE)


class EdgeLifecycleTest(unittest.TestCase):
    def test_mode_mismatch_then_offline_then_restore(self):
        svc = build_service(SITE, EVENTS)
        lm = svc.at_time(21).edge_report("L/M")
        self.assertEqual(lm["status"], MODE_MISMATCH)
        self.assertIn("hdr", lm["restore"]["needs"][0])

        # M 离线：无后续实屏证据，两缝转离线不确定，仅老 sdr 读数可作历史依据。
        at23 = svc.at_time(23)
        expected_view = {"L/M": ["L"], "M/R": ["R"]}  # 每条缝只剩在线屏可单屏查看
        for edge in ("L/M", "M/R"):
            report = at23.edge_report(edge)
            self.assertEqual(report["status"], OFFLINE_UNCERTAIN)
            self.assertEqual(report["view"], expected_view[edge])
            self.assertTrue(report["historical_basis"])
            self.assertEqual(report["historical_basis"][-1]["mode"], "sdr")

        # 探头在离线期间读到 M2(hdr) 且达标：状态仍为离线不确定，但该实读作为
        # 老状态依据保留（current_read），重连确认前只能单屏查看。
        at31 = svc.at_time(31)
        lm31 = at31.edge_report("L/M")
        self.assertEqual(lm31["status"], OFFLINE_UNCERTAIN)
        self.assertEqual(lm31["current_read"]["luts"], ["L2", "M2"])
        self.assertEqual(lm31["view"], ["L"])
        self.assertIn("重连", lm31["restore"]["needs"][0])
        # M/R 同档实测 ΔE=3.9 超差，依据不足，current_read 不升级为保留依据。
        mr31 = at31.edge_report("M/R")
        self.assertEqual(mr31["status"], OFFLINE_UNCERTAIN)
        self.assertIsNone(mr31["current_read"])

        # M 重连且实屏确为 M2/hdr：L/M 转正常可比；M/R 读数超差。
        at53 = svc.at_time(53)
        self.assertEqual(at53.edge_report("L/M")["status"], COMPARABLE)
        mr = at53.edge_report("M/R")
        self.assertEqual(mr["status"], OVER_TOLERANCE)
        self.assertEqual(mr["current_read"]["delta"], 3.9)
        self.assertIn("返调", mr["restore"]["needs"][0])

    def test_lut_change_invalidates_adjacent_edges(self):
        svc = build_service(SITE, EVENTS)
        # M3 刚激活（81），相邻两缝的 M2 实测全部过时。
        at81 = svc.at_time(81)
        for edge in ("L/M", "M/R"):
            self.assertEqual(at81.edge_report(edge)["status"], STALE)
        # M/R 在 82 重测达标；L/M 仍等实测。
        at83 = svc.at_time(83)
        self.assertEqual(at83.edge_report("M/R")["status"], COMPARABLE)
        self.assertEqual(at83.edge_report("L/M")["status"], STALE)
        at100 = svc.at_time(100)
        self.assertEqual(at100.edge_report("L/M")["status"], COMPARABLE)

    def test_late_sdr_read_cannot_backfill_current(self):
        svc = build_service(SITE, EVENTS)
        # 第 15 条消息（received=49）是现场 at=10 的迟到 sdr 读数。
        at49 = svc.at_time(49)
        lm = at49.edge_report("L/M")
        # M 仍离线；当前保留依据是 at=30 的 hdr 实测，迟到 sdr 读数只进历史依据。
        self.assertEqual(lm["status"], OFFLINE_UNCERTAIN)
        self.assertEqual(lm["current_read"]["at"], 30)
        at10_read = next(r for r in lm["historical_basis"] if r["at"] == 10)
        self.assertEqual(at10_read["luts"], ["L1", "M1"])
        # 这条旧读数到达前后，都没有顶替更新的 hdr 实测。
        self.assertEqual(svc.at_time(48).edge_report("L/M")["current_read"]["at"], 30)
        self.assertEqual(svc.at_time(52).edge_report("L/M")["current_read"]["at"], 30)


class CalibrationTest(unittest.TestCase):
    def test_read_outside_all_windows_is_uncalibrated(self):
        svc = service_without_replay()
        svc.apply(_msg(0, "L", "active", {"source": "sdr", "lut": "L1", "actual": 0}))
        svc.apply(_msg(0, "M", "active", {"source": "sdr", "lut": "M1", "actual": 0}))
        # 基线只到 74；80 时刻的读数落在所有窗口外。
        svc.apply(_msg(5, "probe", "read",
                       {"edge": "L/M", "at": 80, "mode": "sdr", "luts": ["L1", "M1"], "delta": 1.0}))
        self.assertEqual(svc.edge_report("L/M")["status"], NO_READ)
        self.assertIsNone(svc.edge_report("L/M")["current_read"])
        flagged = [r for r in svc.probe_report(at=5)["outdated_records"]
                   if r["flag"] == "uncalibrated"]
        self.assertEqual(flagged[0]["at"], 80)

        # 新标定窗口覆盖 80 后，迟到标定消息使历史读数重新可采信。
        svc.apply(_msg(6, "probe", "calibrated", {"id": "cp2", "actual": 75, "until": 120}))
        self.assertEqual(svc.edge_report("L/M")["status"], COMPARABLE)

    def test_trace_calibration_gap_and_windows(self):
        svc = build_service(SITE, EVENTS)
        self.assertIsNone(svc.covering_calibration(74.5))  # 74 与 75 之间无覆盖
        self.assertEqual(svc.covering_calibration(74), "baseline")
        self.assertEqual(svc.covering_calibration(75), "cp2")
        for read in svc.reads:
            self.assertIsNotNone(read.calibration_id)


class SessionTest(unittest.TestCase):
    def test_sign_snapshot_is_frozen(self):
        svc = build_service(SITE, EVENTS)
        sessions = {s["id"]: s for s in svc.sessions_report()}
        old = sessions["old-room"]
        self.assertEqual(old["outcome"], "signed")
        self.assertEqual(old["at"], 9)
        self.assertEqual(old["evidence"]["L/M"]["read"]["luts"], ["L1", "M1"])
        # 后续 hdr 切换不改变已交会话内容。
        again = {s["id"]: s for s in svc.sessions_report()}
        self.assertEqual(again["old-room"], old)

    def test_rejected_sign_records_reasons(self):
        svc = service_without_replay()
        svc.apply(_msg(0, "L", "active", {"source": "hdr", "lut": "L2", "actual": 0}))
        svc.apply(_msg(0, "M", "active", {"source": "sdr", "lut": "M1", "actual": 0}))
        svc.apply(_msg(1, "desk", "sign",
                       {"id": "bad", "mode": "hdr", "edges": ["L/M"]}))
        session = svc.sessions_report()[0]
        self.assertEqual(session["outcome"], "rejected")
        self.assertIn("L/M", session["reasons"])
        self.assertEqual(session["evidence"], {})

    def test_request_verdict_at_deadline(self):
        svc = build_service(SITE, EVENTS)
        before = svc.request_report("hdr-show", at=55)
        self.assertIsNone(before["signable"])
        self.assertEqual(before["status"], "open")
        decided = svc.request_report("hdr-show", at=56)
        self.assertFalse(decided["signable"])
        self.assertEqual(decided["status"], "expired_unmet")
        # 事后返调重测让两缝都达标，也不能追认已过期申请。
        final = svc.request_report("hdr-show")
        self.assertFalse(final["signable"])


class PlanTest(unittest.TestCase):
    def test_display_plan_blockers_and_travel(self):
        # 申请在 t=12 提出，当时三屏都在 sdr 且没有 hdr 色表 load：
        # 计划按申请接收时刻评估，即使事后全部就绪也保持当时结论。
        svc = build_service(SITE, EVENTS)
        plan = svc.display_plan("hdr-show")
        self.assertFalse(plan["feasible"])
        self.assertEqual(plan["start"], 12)
        blockers = {b["screen"] for b in plan["blockers"]}
        self.assertEqual(blockers, {"L", "M", "R"})
        self.assertTrue(all(not b["can_prestage"] for b in plan["blockers"]))

        # t=27：hdr 色表都已 load，L/R 已激活 hdr，M 离线且单槽不能装备用表。
        later = svc.at_time(27).measurement_plan(["L/M", "M/R"], "hdr", start=12, deadline=56)
        self.assertFalse(later["feasible"])
        later_blockers = {(b["screen"], b["can_prestage"]) for b in later["blockers"]}
        self.assertIn(("M", False), later_blockers)
        self.assertFalse(any(sid in ("L", "R") for sid, _ in later_blockers))

        # M 重连进入 hdr 后（at=53），计划可行；两缝间移动 15 秒。
        ready = svc.at_time(53).measurement_plan(["L/M", "M/R"], "hdr", start=53)
        self.assertTrue(ready["feasible"])
        times = [step["earliest_read_at"] for step in ready["schedule"]]
        self.assertEqual(times[1] - times[0], 15)

    def test_dual_slot_prestage_vs_single_slot(self):
        # t=16：L2/M2 已 load 未激活；双槽 L 可先装备用，单槽 M 不能。
        svc = build_service(SITE, EVENTS)
        plan = svc.at_time(16).measurement_plan(["L/M"], "hdr", start=16)
        prestage = {b["screen"]: b["can_prestage"] for b in plan["blockers"]}
        self.assertTrue(prestage["L"])
        self.assertFalse(prestage["M"])

    def test_plan_flags_calibration_expiry(self):
        svc = service_without_replay()
        svc.apply(_msg(0, "L", "active", {"source": "hdr", "lut": "L2", "actual": 0}))
        svc.apply(_msg(0, "M", "active", {"source": "hdr", "lut": "M2", "actual": 0}))
        svc.apply(_msg(0, "R", "active", {"source": "hdr", "lut": "R2", "actual": 0}))
        plan = svc.measurement_plan(["L/M", "M/R"], "hdr", start=70)
        # 70 + 移动 15 = 85 已过基线 74，必须先重新标定。
        self.assertTrue(plan["recalibration_required"])
        self.assertIsNone(plan["meets_deadline"])
        tight = svc.measurement_plan(["L/M"], "hdr", start=70, deadline=72)
        self.assertTrue(tight["meets_deadline"])
        self.assertFalse(tight["recalibration_required"])

    def test_retune_request_on_time_and_affected_edges(self):
        svc = build_service(SITE, EVENTS)
        report = svc.request_report("retune")
        self.assertEqual(report["status"], "on_time")
        self.assertTrue(report["on_time"])
        self.assertEqual(report["completed_actual"], 79)
        self.assertEqual(set(report["remeasure_edges"]), {"L/M", "M/R"})
        plan = svc.retune_plan("retune")
        self.assertEqual(plan["slots"], 1)
        self.assertFalse(plan["can_prestage"])
        self.assertTrue(plan["activation"]["on_time"])

    def test_other_screens_keep_comparability_during_retune(self):
        # 返调只动 M；不经过 M 的比较若存在，应保持原有效档不被波及。
        svc = service_without_replay()
        svc.register_screen("X", slots=2)
        svc.connect_edge("L/X", "L", "X")
        for sid, lut in (("L", "L1"), ("M", "M1"), ("R", "R1"), ("X", "X1")):
            svc.apply(_msg(0, sid, "active", {"source": "sdr", "lut": lut, "actual": 0}))
        svc.apply(_msg(1, "probe", "read",
                       {"edge": "L/X", "at": 1, "mode": "sdr", "luts": ["L1", "X1"], "delta": 0.8}))
        svc.apply(_msg(2, "probe", "read",
                       {"edge": "L/M", "at": 2, "mode": "sdr", "luts": ["L1", "M1"], "delta": 1.1}))
        svc.submit_retune_request("rt", "M", "M1", "M3", by=50)
        # M 色表尚未变更前，两条缝都仍可比。
        self.assertEqual(svc.edge_report("L/X")["status"], COMPARABLE)
        self.assertEqual(svc.edge_report("L/M")["status"], COMPARABLE)
        svc.apply(_msg(10, "M", "active", {"source": "sdr", "lut": "M3", "actual": 9}))
        # 相邻 L/M 立刻失效；不经过 M 的 L/X 保留可比较性。
        self.assertEqual(svc.edge_report("L/M")["status"], STALE)
        self.assertEqual(svc.edge_report("L/X")["status"], COMPARABLE)

    def test_same_whitepoint_old_proof_cannot_sign_other_transfer(self):
        svc = build_service(SITE, EVENTS)
        # t=21：L 已切 hdr、M 仍是 sdr。两年前同白点的 sdr 证明不能签收 hdr 边界。
        view = svc.at_time(21)
        view.apply(_msg(22, "desk", "sign",
                        {"id": "cross-mode", "mode": "hdr", "edges": ["L/M"]}))
        session = view.sessions_report()[-1]
        self.assertEqual(session["outcome"], "rejected")
        self.assertIn("L/M", session["reasons"])


class ProbeAndAdminTest(unittest.TestCase):
    def test_probe_location_and_superseded_records(self):
        svc = build_service(SITE, EVENTS)
        probe = svc.probe_report()
        self.assertEqual(probe["location"], "L/M")
        self.assertEqual(probe["calibration_now"], "cp2")
        # at=10 的 sdr 旧读数在最终 hdr 状态下被标记为色表已替换。
        superseded = [r for r in probe["outdated_records"] if r["flag"] == "superseded_lut"]
        self.assertTrue(any(r["at"] == 10 for r in superseded))

    def test_register_and_connect_admin_flow(self):
        svc = service_without_replay()
        svc.register_screen("X", slots=2)
        svc.connect_edge("M/X", "M", "X")
        svc.submit_display_request("x-show", "sdr", ["M/X"], by=30)
        report = svc.request_report("x-show")
        self.assertEqual(report["edge_status"]["M/X"], NO_READ)
        with self.assertRaises(ServiceError):
            svc.register_screen("X", slots=1)

    def test_unknown_entity_rejected(self):
        svc = service_without_replay()
        with self.assertRaises(ServiceError):
            svc.apply(_msg(0, "Z", "load", {"lut": "Z1", "mode": "sdr"}))
        with self.assertRaises(ServiceError):
            svc.apply(_msg(1, "probe", "read",
                           {"edge": "L/R", "at": 1, "mode": "sdr", "luts": ["a", "b"], "delta": 1}))

    def test_history_view_does_not_mutate_service(self):
        svc = build_service(SITE, EVENTS)
        snapshot = copy.deepcopy(svc.report())
        svc.at_time(20)
        self.assertEqual(svc.report(), snapshot)


def _msg(received, source, kind, data):
    return {"received": received, "source": source, "kind": kind, "data": data}


if __name__ == "__main__":
    unittest.main(verbosity=2)
