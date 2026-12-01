"""拼接屏色表配置与跨屏验收服务。

把联调显示端（屏）、比色探头（移动测量）和远端验收席（desk）合成到同一套
事件溯源配置服务里。领域约定与 ``inputs/events.jsonl`` 一致：

* 时刻单位为秒，色差单位为 ΔE；消息内的现场时刻（``at``/``actual``）可以早于
  系统接收时刻（``received``），迟到记录按现场时刻参与判定。
* ``load`` 只说明色表在屏上留存（受 slots 限制，单槽屏无法装备用表）；
  ``active`` 才说明实屏当前采用的图源档与色表。
* 探头标定有效不等于当前图源使用同一种传递特性：一条实测必须同时满足
  档（mode）、两侧色表（luts 逐位匹配）和标定窗口，才能支撑当前比较。
* 任一屏离线后，没有后续实屏证据时，相关拼接缝只能给出老状态依据或转单屏查看。

仅依赖标准库，兼容 Python 3.11，可用 ``python3 -I`` 运行。
"""
from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from pathlib import Path
import socket
import sys
from typing import Any, Optional

# 边（拼接缝）状态取值
COMPARABLE = "comparable"            # 可作参考：有支撑当前状态的达标实测
MODE_MISMATCH = "mode_mismatch"      # 两侧图源档不一致（如 hdr 对 sdr）
NO_READ = "no_read"                  # 双屏同档但没有任何合格实测
STALE = "stale"                      # 实测对应旧色表，色表变更后已过时
OVER_TOLERANCE = "over_tolerance"    # 实测是当前色表，但 ΔE 超容许差值
OFFLINE_UNCERTAIN = "offline_uncertain"  # 涉及离线屏，当前状态无实屏证据

_STATUS_REASON = {
    COMPARABLE: "当前实测与两侧激活色表匹配且 ΔE 达标，可作跨屏参考",
    MODE_MISMATCH: "两侧实屏图源档不一致，不能跨档比较",
    NO_READ: "双屏同档但缺少标定有效期内的匹配实测",
    STALE: "现有实测对应旧色表，色表变更后需重新实测",
    OVER_TOLERANCE: "当前色表实测 ΔE 超过容许差值，需返调后重测",
    OFFLINE_UNCERTAIN: "涉及离线屏，仅保留老状态依据，当前只能单屏查看",
}


class ServiceError(ValueError):
    """消息引用了未知设备、边或字段非法。"""


@dataclass
class LutRecord:
    lut: str
    mode: str
    loaded_received: int
    summary: Optional[str] = None
    luminance_min: Optional[float] = None
    luminance_max: Optional[float] = None


@dataclass
class Activation:
    lut: str
    mode: str
    actual: int          # 屏端报告的实际激活现场时刻
    received: int        # 系统接收时刻


@dataclass
class Screen:
    screen_id: str
    slots: int
    online: bool = True
    loaded: list[LutRecord] = field(default_factory=list)   # 留存色表，旧 -> 新
    luts: dict[str, LutRecord] = field(default_factory=dict)
    active: Optional[Activation] = None
    activations: list[Activation] = field(default_factory=list)


@dataclass
class ProbeRead:
    edge: str
    at: int
    mode: str
    luts: list[str]
    delta: float
    received: int
    grid: Optional[str] = None
    calibration_id: Optional[str] = None  # 判定时回填，None 表示落在校定窗口外


@dataclass
class Calibration:
    cal_id: str
    actual: Optional[int]   # 生效现场时刻；基线标定无下界
    until: int


@dataclass
class _Request:
    req_id: str
    kind: str               # display / retune
    received: int
    by: int
    mode: Optional[str]
    edges: list[str]
    tolerance: float
    extra: dict[str, Any]


class AcceptanceService:
    """按接收顺序应用设备消息，并回答验收与计划类查询。"""

    def __init__(self, site: dict[str, Any]):
        self.site = site
        self.tolerance: float = float(site["tolerance"])
        self.edges: dict[str, list[str]] = {
            name: list(screens) for name, screens in site["edges"].items()
        }
        self.screens: dict[str, Screen] = {
            sid: Screen(screen_id=sid, slots=int(spec["slots"]))
            for sid, spec in site["screens"].items()
        }
        probe = site["probe"]
        self.probe_units = int(probe["units"])
        self.move_s = int(probe["move_s"])
        self.baseline_until = int(probe["calibrated_until"])
        self.calibrations: list[Calibration] = [
            Calibration("baseline", None, self.baseline_until)
        ]
        self.reads: list[ProbeRead] = []
        self.requests: dict[str, _Request] = {}
        self.sessions: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self._last_received = -1
        self._historical = False

    # ------------------------------------------------------------------ #
    # 消息接入
    # ------------------------------------------------------------------ #
    def apply(self, message: dict[str, Any]) -> None:
        """应用一条完整消息帧（含 received/kind/source/data）。"""
        try:
            received = message["received"]
            kind = message["kind"]
            source = message["source"]
            data = message["data"]
        except (KeyError, TypeError) as exc:
            raise ServiceError("消息缺少 received/kind/source/data 字段") from exc
        if type(received) is not int or not isinstance(kind, str) or not isinstance(source, str):
            raise ServiceError("消息字段类型非法")
        if not isinstance(data, dict):
            raise ServiceError("消息 data 必须是对象")
        if received < self._last_received:
            raise ServiceError("消息接收时刻倒退")
        self._last_received = received
        self.events.append(message)
        handler = getattr(self, f"_on_{kind}", None)
        if handler is None:
            raise ServiceError(f"未知消息分类 {kind!r}")
        handler(received, source, data)

    def replay(self, path: str | Path) -> None:
        """从 jsonl 文件按顺序复放消息。"""
        with Path(path).open(encoding="utf-8") as handle:
            for line, record in enumerate(handle, 1):
                record = record.strip()
                if not record:
                    continue
                try:
                    self.apply(json.loads(record))
                except ServiceError as exc:
                    raise ServiceError(f"第 {line} 行消息无效：{exc}") from exc

    def _screen(self, screen_id: str) -> Screen:
        screen = self.screens.get(screen_id)
        if screen is None:
            raise ServiceError(f"未知屏 {screen_id!r}")
        return screen

    def _edge_screens(self, edge: str) -> tuple[Screen, Screen]:
        if edge not in self.edges:
            raise ServiceError(f"未知拼接缝 {edge!r}")
        a, b = self.edges[edge]
        return self._screen(a), self._screen(b)

    def _on_load(self, received: int, source: str, data: dict[str, Any]) -> None:
        screen = self._screen(source)
        lut, mode = data["lut"], data["mode"]
        if not isinstance(lut, str) or not isinstance(mode, str):
            raise ServiceError("load 字段非法")
        if lut in screen.luts:
            screen.luts[lut].mode = mode
            return
        record = LutRecord(
            lut=lut,
            mode=mode,
            loaded_received=received,
            summary=data.get("summary"),
            luminance_min=_maybe_float(data, "luminance_min"),
            luminance_max=_maybe_float(data, "luminance_max"),
        )
        screen.luts[lut] = record
        screen.loaded.append(record)
        # slots 是可留存色表数（含备用表）；单槽屏装不下第二张，淘汰最旧留存。
        while len(screen.loaded) > screen.slots:
            screen.loaded.pop(0)

    def _activate(self, screen: Screen, data: dict[str, Any], received: int) -> Activation:
        lut, mode, actual = data["lut"], data["source"], data["actual"]
        if not isinstance(lut, str) or not isinstance(mode, str) or type(actual) is not int:
            raise ServiceError("active 字段非法")
        if lut not in screen.luts:
            # 屏端可能直接报告激活而未先报 load：补登记一张留存记录。
            record = LutRecord(lut=lut, mode=mode, loaded_received=received)
            screen.luts[lut] = record
            screen.loaded.append(record)
            while len(screen.loaded) > screen.slots:
                screen.loaded.pop(0)
        activation = Activation(lut=lut, mode=mode, actual=actual, received=received)
        screen.active = activation
        screen.activations.append(activation)
        return activation

    def _on_active(self, received: int, source: str, data: dict[str, Any]) -> None:
        screen = self._screen(source)
        self._activate(screen, data, received)
        screen.online = True

    def _on_offline(self, received: int, source: str, data: dict[str, Any]) -> None:
        self._screen(source).online = False

    def _on_online(self, received: int, source: str, data: dict[str, Any]) -> None:
        screen = self._screen(source)
        screen.online = True
        # 重连上报会说明离线期间实屏实际采用的色表与档。
        if {"lut", "source", "actual"}.issubset(data):
            self._activate(screen, data, received)

    def _on_calibrated(self, received: int, source: str, data: dict[str, Any]) -> None:
        cal_id, actual, until = data["id"], data["actual"], data["until"]
        if not isinstance(cal_id, str) or type(actual) is not int or type(until) is not int:
            raise ServiceError("calibrated 字段非法")
        if until < actual:
            raise ServiceError("标定有效期结束早于生效时刻")
        self.calibrations.append(Calibration(cal_id, actual, until))

    def _on_read(self, received: int, source: str, data: dict[str, Any]) -> None:
        edge = data["edge"]
        if edge not in self.edges:
            raise ServiceError(f"未知拼接缝 {edge!r}")
        luts = data["luts"]
        if (not isinstance(luts, list) or len(luts) != 2
                or not all(isinstance(x, str) for x in luts)):
            raise ServiceError("read.luts 必须是两个色表名")
        at, mode, delta = data["at"], data["mode"], data["delta"]
        if type(at) is not int or not isinstance(mode, str) or not isinstance(delta, (int, float)):
            raise ServiceError("read 字段非法")
        self.reads.append(
            ProbeRead(
                edge=edge,
                at=at,
                mode=mode,
                luts=list(luts),
                delta=float(delta),
                received=received,
                grid=data.get("grid"),
                calibration_id=self.covering_calibration(at),
            )
        )

    def _on_request(self, received: int, source: str, data: dict[str, Any]) -> None:
        req_id = data["id"]
        if req_id in self.requests:
            raise ServiceError(f"申请编号 {req_id!r} 重复")
        if "screen" in data:  # 返调申请
            screen = self._screen(data["screen"])
            if data["from"] not in screen.luts:
                raise ServiceError("返调起始色表不是该屏已知色表")
            req = _Request(
                req_id=req_id, kind="retune", received=received, by=int(data["by"]),
                mode=None, edges=self.adjacent_edges(data["screen"]),
                tolerance=self.tolerance, extra={"screen": data["screen"],
                                                  "from": data["from"], "to": data["to"]},
            )
        else:                 # 图源显示申请
            edges = list(data["edges"])
            for edge in edges:
                if edge not in self.edges:
                    raise ServiceError(f"未知拼接缝 {edge!r}")
            req = _Request(
                req_id=req_id, kind="display", received=received, by=int(data["by"]),
                mode=data["mode"], edges=edges,
                tolerance=float(data.get("tolerance", self.tolerance)), extra={},
            )
        self.requests[req_id] = req

    def _on_sign(self, received: int, source: str, data: dict[str, Any]) -> None:
        session_id = data["id"]
        if any(s["id"] == session_id for s in self.sessions):
            raise ServiceError(f"验收会话 {session_id!r} 重复签收")
        mode = data["mode"]
        tolerance = float(data.get("tolerance", self.tolerance))
        evidence: dict[str, Any] = {}
        reasons: dict[str, str] = {}
        for edge in data["edges"]:
            report = self._edge_report_now(edge, received)
            read = report.get("current_read")
            ok = (report["status"] == COMPARABLE and report.get("mode") == mode
                  and read is not None and read["delta"] <= tolerance)
            if ok:
                a, b = self._edge_screens(edge)
                evidence[edge] = {
                    "read": dict(read),
                    "active": {
                        a.screen_id: _activation_dict(a.active),
                        b.screen_id: _activation_dict(b.active),
                    },
                    "tolerance": tolerance,
                }
            else:
                reasons[edge] = report["reason"]
        outcome = "signed" if not reasons else "rejected"
        # 快照按值保存：已交会话永远按当时采用的显示和测量证据查询。
        self.sessions.append({
            "id": session_id,
            "at": received,
            "mode": mode,
            "edges": list(data["edges"]),
            "outcome": outcome,
            "reasons": reasons,
            "evidence": evidence,
        })

    # ------------------------------------------------------------------ #
    # 标定与实测
    # ------------------------------------------------------------------ #
    def covering_calibration(self, at: int) -> Optional[str]:
        """返回覆盖现场时刻 ``at`` 的标定 id；落在所有窗口外返回 None。"""
        for cal in reversed(self.calibrations):
            if (cal.actual is None or at >= cal.actual) and at <= cal.until:
                return cal.cal_id
        return None

    def _calibrated_reads(self, edge: str, at: int) -> list[ProbeRead]:
        # 视图时刻 at 比较的是消息接收时刻（迟到记录在 received 前不可见）；
        # 读数自身的现场 at 用于和激活时刻、标定窗口比较。
        return [
            r for r in self.reads
            if r.edge == edge and r.received <= at
            and (r.calibration_id or self.covering_calibration(r.at)) is not None
        ]

    def adjacent_edges(self, screen_id: str) -> list[str]:
        return [name for name, pair in self.edges.items() if screen_id in pair]

    def _matching_current_read(self, a: Screen, b: Screen, edge: str,
                               at: int) -> Optional[ProbeRead]:
        """找与两屏最后已知激活档/色表一致、且晚于最近激活的标定实测。"""
        if a.active is None or b.active is None or a.active.mode != b.active.mode:
            return None
        current_luts = [a.active.lut, b.active.lut]
        activated_at = max(a.active.actual, b.active.actual)
        matched = [
            r for r in self._calibrated_reads(edge, at)
            if r.mode == a.active.mode and r.luts == current_luts and r.at >= activated_at
        ]
        return max(matched, key=lambda r: (r.at, r.received), default=None)

    def _offline_evidence_read(self, a: Screen, b: Screen, edge: str,
                               at: int) -> Optional[ProbeRead]:
        """离线期间的实屏证据匹配。

        离线屏可能已切换档/色表但未上报，因此不能只按屏端缓存的激活状态过滤；
        探头在标定窗口内直接读到的档与色表，就是该时刻实屏状态的证据，即使该
        色表因单槽淘汰已不在留存列表里。只要求：读数晚于两屏最后已知激活时刻、
        两侧同档且色表与屏端已知色表的档一致。取最新一条，交由调用方按 ΔE
        判断能否保留老状态依据。
        """
        candidates = []
        # 只有在线屏的缓存激活时刻有约束力；离线屏可能已静默切换，不参与约束。
        bound = max(
            [s.active.actual for s in (a, b) if s.online and s.active is not None],
            default=-1,
        )
        for read in self._calibrated_reads(edge, at):
            if read.at < bound:
                continue
            lut_a = a.luts.get(read.luts[0])
            lut_b = b.luts.get(read.luts[1])
            if lut_a is None or lut_b is None or lut_a.mode != read.mode or lut_b.mode != read.mode:
                continue
            candidates.append(read)
        return max(candidates, key=lambda r: (r.at, r.received), default=None)

    # ------------------------------------------------------------------ #
    # 拼接缝判定
    # ------------------------------------------------------------------ #
    def edge_report(self, edge: str, at: Optional[int] = None) -> dict[str, Any]:
        """回答一条拼接缝现在能否作参考，以及什么实测会让比较重新成立。

        传入历史时刻 ``at`` 时，按接收时刻截断事件重放，保证离线/在线、激活
        状态都回到当时视图；缺省为当前（最后接收时刻）。
        """
        if self._historical or at is None or at == self._last_received:
            return self._edge_report_now(edge, at if at is not None else self._last_received)
        return self.at_time(at)._edge_report_now(edge, at)

    def _edge_report_now(self, edge: str, at: int) -> dict[str, Any]:
        a, b = self._edge_screens(edge)
        view = [s.screen_id for s in (a, b) if s.online]
        basis = [_read_dict(r) for r in sorted(
            self._calibrated_reads(edge, at), key=lambda r: (r.at, r.received))]
        report: dict[str, Any] = {
            "edge": edge,
            "screens": [a.screen_id, b.screen_id],
            "view": view,
            "status": None,
            "reason": None,
            "mode": None,
            "current_read": None,
            "historical_basis": basis,
            "restore": None,
        }

        if not a.online or not b.online:
            missing = [s.screen_id for s in (a, b) if not s.online]
            # 离线屏可能已激活新色表也可能仅保存。只要屏未重连，状态一律保持
            # 离线不确定；若探头最新读数落在标定窗口、色表均为两屏已知色表且
            # ΔE 达标，则作为实屏证据保留老状态的可比较依据，重连确认前仍只能
            # 单屏查看，不能当全新实测签收。
            evidence = self._offline_evidence_read(a, b, edge, at)
            valid_evidence = evidence is not None and evidence.delta <= self.tolerance
            if valid_evidence:
                report["mode"] = evidence.mode
                report["current_read"] = _read_dict(evidence)
                report["reason"] = (f"屏 {','.join(missing)} 离线；探头 at={evidence.at} "
                                    "实测落在标定窗口且 ΔE 达标，保留老状态依据，"
                                    "重连确认前只能单屏查看")
            else:
                report["reason"] = _STATUS_REASON[OFFLINE_UNCERTAIN]
            report["status"] = OFFLINE_UNCERTAIN
            report["restore"] = {
                "needs": [f"屏 {sid} 重连并上报实屏激活状态" for sid in missing],
                "then": "若色表或档有变更则重新实测，否则以重连确认接续老状态依据",
                "view_only": view,
            }
            return report

        if a.active is None or b.active is None:
            report["status"] = NO_READ
            report["reason"] = "存在尚未报告实屏激活状态的屏"
            report["restore"] = {"needs": ["等待两侧 active 上报"], "then": "安排探头实测"}
            return report

        act_a, act_b = a.active, b.active
        report["mode"] = act_a.mode
        if act_a.mode != act_b.mode:
            report["status"] = MODE_MISMATCH
            report["reason"] = _STATUS_REASON[MODE_MISMATCH]
            report["restore"] = {
                "needs": [f"统一两侧图源档（当前 {a.screen_id}={act_a.mode}，"
                          f"{b.screen_id}={act_b.mode}）"],
                "then": "同档后补探头实测",
            }
            return report

        current_luts = [act_a.lut, act_b.lut]
        report["restore"] = {
            "needs": [],
            "required_read": {"edge": edge, "mode": act_a.mode, "luts": current_luts},
            "note": "实测必须晚于两侧最近激活时刻且落在标定有效期内",
        }
        latest = self._matching_current_read(a, b, edge, at)
        if latest is None:
            stale = [r for r in self._calibrated_reads(edge, at) if r.luts != current_luts]
            report["status"] = STALE if stale else NO_READ
            report["reason"] = _STATUS_REASON[report["status"]]
            return report

        report["current_read"] = _read_dict(latest)
        if latest.delta > self.tolerance:
            report["status"] = OVER_TOLERANCE
            report["reason"] = _STATUS_REASON[OVER_TOLERANCE]
            report["restore"] = {
                "needs": [f"对 ΔE={latest.delta:g} 超差的一侧返调色表（容许 {self.tolerance:g}）"],
                "then": "激活新色表后重新实测该缝",
                "required_read": {"edge": edge, "mode": act_a.mode},
            }
            return report

        report["status"] = COMPARABLE
        report["reason"] = _STATUS_REASON[COMPARABLE]
        return report

    def edges_report(self, at: Optional[int] = None) -> dict[str, Any]:
        if not self._historical and at is not None and at != self._last_received:
            return self.at_time(at).edges_report(at)
        return {edge: self._edge_report_now(edge, at if at is not None else self._last_received)
                for edge in self.edges}

    # ------------------------------------------------------------------ #
    # 申请与计划
    # ------------------------------------------------------------------ #
    def request_report(self, req_id: str, at: Optional[int] = None) -> dict[str, Any]:
        req = self.requests[req_id]
        if at is None:
            at = self._last_received
        if not self._historical and at != self._last_received:
            return self.at_time(at).request_report(req_id, at)
        if req.kind == "display":
            # 显示申请到点判定按当时（by 时刻）证据冻结；事后恢复不能追认过期申请。
            eval_at = min(at, req.by)
        else:
            # 返调是持续跟踪的现场进度，边状态始终按当前视图回答。
            eval_at = at
        edge_status = {edge: self._edge_report_now(edge, eval_at) for edge in req.edges}
        result: dict[str, Any] = {
            "id": req.req_id,
            "kind": req.kind,
            "received": req.received,
            "by": req.by,
            "edges": req.edges,
            "tolerance": req.tolerance,
            "status": "open" if at < req.by else "decided",
            "signable": None,
            "edge_status": {e: s["status"] for e, s in edge_status.items()},
            "reasons": {e: s["reason"] for e, s in edge_status.items()
                        if s["status"] != COMPARABLE},
        }
        if req.kind == "display":
            result["mode"] = req.mode
            if at >= req.by:
                result["signable"] = self._display_signable(req, edge_status)
                result["status"] = "eligible" if result["signable"] else "expired_unmet"
        else:
            result["status"] = "open"
            result.update(self._retune_progress(req, at))
        return result

    def _display_signable(self, req: _Request, edge_status: dict[str, dict[str, Any]]) -> bool:
        return all(
            s["status"] == COMPARABLE and s.get("mode") == req.mode
            and s["current_read"] is not None
            and s["current_read"]["delta"] <= req.tolerance
            for s in edge_status.values()
        )

    def _retune_progress(self, req: _Request, at: int) -> dict[str, Any]:
        screen = self._screen(req.extra["screen"])
        target = req.extra["to"]
        out: dict[str, Any] = {"screen": screen.screen_id, "from": req.extra["from"], "to": target}
        activation = next((x for x in reversed(screen.activations) if x.lut == target), None)
        if activation is None:
            out["status"] = "awaiting_activation" if at < req.by else "missed_deadline"
            out["completed_actual"] = None
            out["on_time"] = False
        else:
            out["completed_actual"] = activation.actual
            out["on_time"] = activation.actual <= req.by
            out["status"] = "on_time" if out["on_time"] else "late"
            # 色表变更使相邻两缝的旧实测失去适用条件，需重测才能重新签收。
            out["remeasure_edges"] = list(req.edges)
            out["edges_pending"] = [
                edge for edge in req.edges
                if self._edge_report_now(edge, at)["status"] != COMPARABLE
            ]
        return out

    def measurement_plan(self, edges: list[str], mode: str,
                         start: Optional[int] = None,
                         deadline: Optional[int] = None) -> dict[str, Any]:
        """为单支移动探头生成实测计划，兼顾显示区域、备用表与移动时间。"""
        if start is None:
            start = self._last_received
        blockers: list[dict[str, Any]] = []
        for edge in edges:
            a, b = self._edge_screens(edge)
            for screen in (a, b):
                if not screen.online:
                    blockers.append(_blocker(edge, screen, "屏离线，等待重连上报", False))
                elif screen.active is None or screen.active.mode != mode:
                    standby = [x.lut for x in screen.loaded
                               if x.mode == mode and (screen.active is None or x.lut != screen.active.lut)]
                    blockers.append(_blocker(
                        edge, screen,
                        f"未在 {mode} 档激活" + (f"，可先装备用表 {standby}" if standby else
                                                "，且无该档备用色表"),
                        can_prestage=bool(standby) and screen.slots > 1,
                    ))

        schedule: list[dict[str, Any]] = []
        recalibration_required = False
        if not blockers:
            location = self.reads[-1].edge if self.reads else None
            clock = start
            remaining = list(edges)
            while remaining:
                nxt = min(remaining, key=lambda e: (0 if e == location else 1, e))
                if location is not None and nxt != location:
                    clock += self.move_s
                schedule.append({"edge": nxt, "earliest_read_at": clock, "mode": mode})
                location = nxt
                remaining.remove(nxt)
            finish = schedule[-1]["earliest_read_at"] if schedule else start
            cal_id = self.covering_calibration(finish)
            recalibration_required = cal_id is None
            meets = None if deadline is None else finish <= deadline
        else:
            finish = None
            meets = None if deadline is None else False
        return {
            "edges": list(edges),
            "mode": mode,
            "start": start,
            "blockers": blockers,
            "feasible": not blockers,
            "schedule": schedule,
            "finish_at": finish,
            "deadline": deadline,
            "meets_deadline": meets,
            "move_s": self.move_s,
            "recalibration_required": recalibration_required,
            "calibration_until": _calibration_end(self, start),
        }

    def display_plan(self, req_id: str) -> dict[str, Any]:
        req = self.requests[req_id]
        if req.kind != "display":
            raise ServiceError(f"{req_id!r} 不是显示申请")
        # 计划回答的是申请提出时能否排得过来：在申请接收时刻的历史视图上评估。
        service = self if self._historical else self.at_time(req.received)
        plan = service.measurement_plan(req.edges, req.mode, start=req.received,
                                        deadline=req.by)
        plan["request"] = req_id
        return plan

    def retune_plan(self, req_id: str) -> dict[str, Any]:
        req = self.requests[req_id]
        if req.kind != "retune":
            raise ServiceError(f"{req_id!r} 不是返调申请")
        screen = self._screen(req.extra["screen"])
        target = req.extra["to"]
        blockers: list[dict[str, Any]] = []
        standby = target in screen.luts
        if not standby:
            blockers.append({
                "edge": None, "screen": screen.screen_id,
                "reason": f"目标色表 {target} 尚未 load 到屏上",
                "can_prestage": screen.slots > 1,
            })
        if screen.active is not None and screen.active.lut == target:
            activation_at = screen.active.actual
        else:
            activation_at = None
        # 返调后档取屏端当前激活档；激活前不生成实测计划，只报准备阻塞。
        mode_hint = screen.active.mode if screen.active is not None else None
        measure = (self.measurement_plan(req.edges, mode_hint, start=req.by)
                   if mode_hint is not None else None)
        return {
            "request": req_id,
            "screen": screen.screen_id,
            "from": req.extra["from"],
            "to": target,
            "deadline": req.by,
            "slots": screen.slots,
            "can_prestage": screen.slots > 1 and not blockers,
            "blockers": blockers,
            "activation": {"completed_actual": activation_at,
                           "on_time": activation_at is not None and activation_at <= req.by},
            "remeasure_plan": measure,
        }

    # ------------------------------------------------------------------ #
    # 探头与整站报告
    # ------------------------------------------------------------------ #
    def probe_report(self, at: Optional[int] = None) -> dict[str, Any]:
        if not self._historical and at is not None and at != self._last_received:
            return self.at_time(at).probe_report(at)
        if at is None:
            at = self._last_received
        latest_by_edge: dict[str, ProbeRead] = {}
        outdated: list[dict[str, Any]] = []
        for read in self.reads:
            # at 是系统视图时刻：记录按接收时刻进入视图，现场时刻可以更早或更晚。
            if read.received > at:
                continue
            cal = read.calibration_id or self.covering_calibration(read.at)
            if cal is None:
                # 落在校定窗口外的记录不进入当前证据，只作为过时记录列出。
                outdated.append({**_read_dict(read), "flag": "uncalibrated"})
                continue
            latest_by_edge[read.edge] = max(
                latest_by_edge.get(read.edge, read), read, key=lambda r: (r.at, r.received)
            )
            a, b = self._edge_screens(read.edge)
            # 色表已替换与标定超窗是两个正交问题；过时记录可解释旧版本，
            # 但不能充作当前实测。
            if a.active and b.active and read.luts != [a.active.lut, b.active.lut]:
                outdated.append({**_read_dict(read), "flag": "superseded_lut"})
        last = self.reads[-1] if self.reads else None
        return {
            "units": self.probe_units,
            "move_s": self.move_s,
            "location": None if last is None else last.edge,
            "calibration_now": self.covering_calibration(at),
            "calibrations": [{"id": c.cal_id, "actual": c.actual, "until": c.until}
                             for c in self.calibrations],
            "latest_by_edge": {e: _read_dict(r) for e, r in latest_by_edge.items()},
            "outdated_records": outdated,
        }

    def screen_report(self, screen_id: str) -> dict[str, Any]:
        screen = self._screen(screen_id)
        return {
            "screen": screen_id,
            "slots": screen.slots,
            "online": screen.online,
            "active": _activation_dict(screen.active),
            "loaded": [{"lut": x.lut, "mode": x.mode, "summary": x.summary,
                        "luminance": None if x.luminance_min is None
                        else [x.luminance_min, x.luminance_max]}
                       for x in screen.loaded],
        }

    def sessions_report(self) -> list[dict[str, Any]]:
        # 返回深拷贝，调用方改动不到内部快照。
        return json.loads(json.dumps(self.sessions, ensure_ascii=False))

    def report(self, at: Optional[int] = None) -> dict[str, Any]:
        if not self._historical and at is not None and at != self._last_received:
            return self.at_time(at).report(at)
        at = self._last_received
        return {
            "at": at,
            "tolerance": self.tolerance,
            "screens": {sid: self.screen_report(sid) for sid in self.screens},
            "probe": self.probe_report(at),
            "edges": self.edges_report(at),
            "requests": {rid: self.request_report(rid, at) for rid in self.requests},
            "plans": {rid: (self.display_plan(rid) if req.kind == "display"
                            else self.retune_plan(rid))
                      for rid, req in self.requests.items()},
            "sessions": self.sessions_report(),
        }

    def at_time(self, at: int) -> "AcceptanceService":
        """构造只应用 ``received <= at`` 消息的历史视图（已交会话按当时证据查询）。"""
        clone = AcceptanceService(self.site)
        clone._historical = True
        for message in self.events:
            if message["received"] <= at:
                clone.apply(message)
        return clone

    # ------------------------------------------------------------------ #
    # 管理员操作（与设备消息走同一套服务协议）
    # ------------------------------------------------------------------ #
    def register_screen(self, screen_id: str, slots: int, **spec: Any) -> dict[str, Any]:
        if screen_id in self.screens:
            raise ServiceError(f"屏 {screen_id!r} 已登记")
        if type(slots) is not int or slots < 1:
            raise ServiceError("slots 必须为正整数")
        self.screens[screen_id] = Screen(screen_id=screen_id, slots=slots)
        self.site["screens"][screen_id] = {"slots": slots, **spec}
        return self.screen_report(screen_id)

    def connect_edge(self, edge: str, screen_a: str, screen_b: str) -> None:
        if edge in self.edges:
            raise ServiceError(f"拼接缝 {edge!r} 已存在")
        for sid in (screen_a, screen_b):
            self._screen(sid)
        self.edges[edge] = [screen_a, screen_b]
        self.site["edges"][edge] = [screen_a, screen_b]

    def submit_display_request(self, req_id: str, mode: str, edges: list[str],
                               by: int, tolerance: Optional[float] = None) -> dict[str, Any]:
        data: dict[str, Any] = {"id": req_id, "mode": mode, "edges": edges, "by": by}
        if tolerance is not None:
            data["tolerance"] = tolerance
        self._on_request(self._last_received, "admin", data)
        return self.request_report(req_id)

    def submit_retune_request(self, req_id: str, screen_id: str,
                              from_lut: str, to_lut: str, by: int) -> dict[str, Any]:
        self._on_request(self._last_received, "admin",
                         {"id": req_id, "screen": screen_id,
                          "from": from_lut, "to": to_lut, "by": by})
        return self.request_report(req_id)


# ---------------------------------------------------------------------- #
# 辅助函数
# ---------------------------------------------------------------------- #
def _maybe_float(data: dict[str, Any], key: str) -> Optional[float]:
    value = data.get(key)
    return None if value is None else float(value)


def _activation_dict(activation: Optional[Activation]) -> Optional[dict[str, Any]]:
    if activation is None:
        return None
    return {"lut": activation.lut, "mode": activation.mode,
            "actual": activation.actual, "received": activation.received}


def _read_dict(read: ProbeRead) -> dict[str, Any]:
    return {
        "edge": read.edge, "at": read.at, "mode": read.mode, "luts": list(read.luts),
        "delta": read.delta, "received": read.received, "grid": read.grid,
        "calibration": read.calibration_id,
    }


def _blocker(edge: str, screen: Screen, reason: str, can_prestage: bool) -> dict[str, Any]:
    return {"edge": edge, "screen": screen.screen_id,
            "reason": reason, "can_prestage": can_prestage}


def _calibration_end(service: AcceptanceService, at: int) -> Optional[int]:
    cal_id = service.covering_calibration(at)
    if cal_id is None:
        return None
    return next(c.until for c in service.calibrations if c.cal_id == cal_id)


def load_site(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def build_service(site_path: str | Path, events_path: Optional[str | Path] = None) -> AcceptanceService:
    service = AcceptanceService(load_site(site_path))
    if events_path is not None:
        service.replay(events_path)
    return service


# ---------------------------------------------------------------------- #
# 命令行
# ---------------------------------------------------------------------- #
def _print_json(obj: Any) -> None:
    json.dump(obj, sys.stdout, ensure_ascii=False, indent=2, sort_keys=False)
    sys.stdout.write("\n")


def _serve(service: AcceptanceService, port: int) -> None:
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen(1)
        print(f"listening on 127.0.0.1:{port}", file=sys.stderr)
        client, _ = listener.accept()
        with client, client.makefile("r", encoding="utf-8") as handle:
            for line, record in enumerate(handle, 1):
                record = record.strip()
                if not record:
                    continue
                try:
                    service.apply(json.loads(record))
                except ServiceError as exc:
                    raise SystemExit(f"第 {line} 行消息无效：{exc}")
    _print_json(service.report())


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="拼接屏色表配置与跨屏验收服务")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_site(p: argparse.ArgumentParser) -> None:
        p.add_argument("--site", default="inputs/site.json", type=Path, help="站点配置路径")

    p_replay = sub.add_parser("replay", help="复放消息文件并输出整站报告")
    p_replay.add_argument("events", type=Path)
    add_site(p_replay)
    p_replay.add_argument("--at", type=int, default=None, help="只应用到该接收时刻的历史视图")

    p_serve = sub.add_parser("serve", help="监听 TCP 接入设备消息，连接结束后输出报告")
    p_serve.add_argument("--port", type=int, required=True)
    add_site(p_serve)

    p_edge = sub.add_parser("edge", help="查看单条拼接缝的参考状态与恢复条件")
    p_edge.add_argument("events", type=Path)
    p_edge.add_argument("--edge", required=True)
    p_edge.add_argument("--at", type=int, default=None)
    add_site(p_edge)

    p_probe = sub.add_parser("probe", help="查看探头回报与过时记录")
    p_probe.add_argument("events", type=Path)
    p_probe.add_argument("--at", type=int, default=None)
    add_site(p_probe)

    p_register = sub.add_parser("register-screen", help="生成管理员登记屏的消息帧")
    p_register.add_argument("screen")
    p_register.add_argument("slots", type=int)

    p_request = sub.add_parser("request", help="生成验收席显示申请消息帧")
    p_request.add_argument("id")
    p_request.add_argument("mode")
    p_request.add_argument("edges", nargs="+")
    p_request.add_argument("--by", type=int, required=True)
    p_request.add_argument("--tolerance", type=float, default=None)

    p_retune = sub.add_parser("retune", help="生成管理员返调申请消息帧")
    p_retune.add_argument("id")
    p_retune.add_argument("screen")
    p_retune.add_argument("from_lut")
    p_retune.add_argument("to_lut")
    p_retune.add_argument("--by", type=int, required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "replay":
            _print_json(build_service(args.site, args.events).report(args.at))
        elif args.command == "serve":
            _serve(AcceptanceService(load_site(args.site)), args.port)
        elif args.command == "edge":
            _print_json(build_service(args.site, args.events).edge_report(args.edge, args.at))
        elif args.command == "probe":
            _print_json(build_service(args.site, args.events).probe_report(args.at))
        elif args.command == "register-screen":
            _print_json({"received": 0, "kind": "register", "source": "admin",
                         "data": {"screen": args.screen, "slots": args.slots}})
        elif args.command == "request":
            data = {"id": args.id, "mode": args.mode, "edges": args.edges, "by": args.by}
            if args.tolerance is not None:
                data["tolerance"] = args.tolerance
            _print_json({"received": 0, "kind": "request", "source": "desk", "data": data})
        elif args.command == "retune":
            _print_json({"received": 0, "kind": "request", "source": "admin", "data": {
                "id": args.id, "screen": args.screen, "from": args.from_lut,
                "to": args.to_lut, "by": args.by}})
    except (ServiceError, FileNotFoundError, json.JSONDecodeError) as exc:
        parser.exit(1, f"错误：{exc}\n")


if __name__ == "__main__":
    main()
