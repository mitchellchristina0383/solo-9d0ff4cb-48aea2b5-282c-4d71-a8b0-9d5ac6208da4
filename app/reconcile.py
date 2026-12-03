"""岔口漏读核对：通行记录 -> 每件工件所有可能出料道 -> 与网关终判比对。

业务背景
--------
岔口条码漏读后，值班工程师把以下两类材料提交给核对 API：

1. ``submission_ids``：全批 **已终判** 送检号，严格按**入线顺序**排列（1..50 件）；
2. ``lanes``：三条出料道（``pass`` 放行道 / ``reject`` 剔除道 / ``manual`` 转人工道）
   各自的**实际通过顺序**通行记录；漏读的那一格用 ``null`` 或空串留空。

物理约束（题目给定）
~~~~~~~~~~~~~~~~~~~~
- 每件工件只过一道（三件道格总数必须等于批件数 N）；
- 同道不超车：同一条道上，越靠后的通过格，其对应工件在入线顺序中也越靠后；
- 不同道之间不做先后约束（三道物理路径/速度不同，跨道相对顺序不可考）；
- 非空格是读到的送检号，钉住该件；空格是漏读格，身份未知。

推断算法
~~~~~~~~
把一次合法对应看成长度 N 的道序列 ``w[0..N-1]``：``w[i]`` 表示入线第 i 件
（``entry_ids[i]``）最终进入的道。每条道按 ``w`` 中出现顺序消费该道的通行格：

- 分配第 i 件到道 l 时，消费道 l 当前第 ``c_l`` 个格；
- 若该格钉着送检号（对应入线下标 p），必须有 ``p == i``；空格任意；
- 每道消费格数不得超过其格数，终态各道计数必须等于各道格数。

用前向 DP 求可达状态与合法对应总数，再用后向 DP 求“可完成”状态，
从而得到每件工件在**所有**合法对应中的可能道集合。判定规则严格按题意：

- 网关终判 ``gw`` 不在可能集合中（所有可能去向都与终判不符）
  => ``wrong_lane=true``（确认错道）；
- ``gw`` 在可能集合中 => 记录与终判相容；可能集合 >1 时标记 ``ambiguous``
  （多解，记录本身不足以唯一还原，不得判错）；
- 结构上无法对应全批（格数不符、道内/跨道重复单号、出现批外单号、
  锚点顺序矛盾导致零解）=> ``check_status="conflict"``，整批报冲突；
- 入线单号在网关查不到终判（不存在或仍 processing）=>
  ``check_status="rejected"``，整批退回并列出这些单号。

本模块的纯函数 ``analyze_reconciliation`` 不依赖 FastAPI/引擎，便于单测；
``run_reconciliation`` 负责从引擎取终判。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .engine import DESTINATION_CN, SOURCE_CN, now_iso

# 三条出料道的规范键（与网关 destination 取值一致）。
LANE_PASS = "pass"
LANE_REJECT = "reject"
LANE_MANUAL = "manual"
LANES: tuple[str, ...] = (LANE_PASS, LANE_REJECT, LANE_MANUAL)

LANE_CN: dict[str, str] = {
    LANE_PASS: "放行道",
    LANE_REJECT: "剔除道",
    LANE_MANUAL: "转人工道",
}

# 请求中可能出现的道名别名（小写、去空白后匹配；中文原样匹配）。
LANE_ALIASES: dict[str, str] = {
    "pass": LANE_PASS,
    "pass_lane": LANE_PASS,
    "passlane": LANE_PASS,
    "passage": LANE_PASS,
    "pass_track": LANE_PASS,
    "p": LANE_PASS,
    "放行": LANE_PASS,
    "放⾏": LANE_PASS,  # 兼容个别异体字
    "放行道": LANE_PASS,
    "放行道": LANE_PASS,
    "pass道": LANE_PASS,
    "ok": LANE_PASS,
    "reject": LANE_REJECT,
    "reject_lane": LANE_REJECT,
    "rejectlane": LANE_REJECT,
    "rejection": LANE_REJECT,
    "reject_track": LANE_REJECT,
    "r": LANE_REJECT,
    "ng": LANE_REJECT,
    "剔除": LANE_REJECT,
    "剔除道": LANE_REJECT,
    "剔除通道": LANE_REJECT,
    "reject道": LANE_REJECT,
    "manual": LANE_MANUAL,
    "manual_lane": LANE_MANUAL,
    "manuallane": LANE_MANUAL,
    "manual_track": LANE_MANUAL,
    "m": LANE_MANUAL,
    "human": LANE_MANUAL,
    "人工": LANE_MANUAL,
    "人工道": LANE_MANUAL,
    "转人工": LANE_MANUAL,
    "转人工道": LANE_MANUAL,
    "转人工通道": LANE_MANUAL,
    "manual道": LANE_MANUAL,
}

# 入线顺序字段的别名。
ENTRY_ID_KEYS: tuple[str, ...] = (
    "submission_ids",
    "submission_id_list",
    "submissionids",
    "entry_ids",
    "entry_id_list",
    "entry_order",
    "entry_sequence",
    "entry",
    "order",
    "ordered_ids",
    "ids",
    "batch_ids",
    "submissions",
    "送检号",
    "送检号列表",
    "入线顺序",
    "入线单号",
    "入线顺序单号",
    "入线顺序送检号",
)

# 车道记录容器字段的别名。
LANES_CONTAINER_KEYS: tuple[str, ...] = (
    "lanes",
    "lane_records",
    "lane_record",
    "lane_pass_records",
    "pass_records",
    "records",
    "通行记录",
    "车道记录",
    "出料道记录",
    "三道记录",
)

# 格子若是对象，取单号用的键。
CELL_ID_KEYS: tuple[str, ...] = (
    "submission_id",
    "submissionid",
    "submission",
    "id",
    "sid",
    "barcode",
    "barcode_id",
    "barcode_code",
    "code",
    "单号",
    "送检号",
    "条码",
    "条码号",
)


class ReconcilePayloadError(ValueError):
    """请求体结构无法规范化（映射为 422）。"""


@dataclass
class Conflict:
    code: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}


# --------------------------------------------------------------------------- #
# 请求规范化：兼容规范 JSON、扁平三列、中文字段、对象格等多种提交形态
# --------------------------------------------------------------------------- #
def _canonical_lane_key(key: Any) -> Optional[str]:
    if key is None:
        return None
    raw = str(key).strip()
    if not raw:
        return None
    if raw in LANE_ALIASES:
        return LANE_ALIASES[raw]
    low = raw.lower().replace(" ", "").replace("-", "_")
    if low in LANE_ALIASES:
        return LANE_ALIASES[low]
    return None


def _coerce_cell(cell: Any) -> Optional[str]:
    """把一个通行格规范化为送检号字符串；漏读格返回 None。"""
    if cell is None:
        return None
    if isinstance(cell, bool):
        # 布尔不是合法单号；True/False 只可能是误填。
        raise ReconcilePayloadError(f"通行记录格不能是布尔值：{cell!r}")
    if isinstance(cell, str):
        text = cell.strip()
        return text or None
    if isinstance(cell, (int, float)):
        # 数字条码也接受（网关单号虽为 INS- 字符串，但宽松转换后由批内匹配判定）。
        return str(cell)
    if isinstance(cell, dict):
        for key in CELL_ID_KEYS:
            if key in cell and cell[key] is not None:
                value = cell[key]
                if isinstance(value, str):
                    text = value.strip()
                else:
                    text = str(value).strip()
                if text:
                    return text
        if cell.get("blank") is True or cell.get("missed") is True or cell.get("missing") is True:
            return None
        raise ReconcilePayloadError(f"无法识别的通行记录格对象（缺少单号字段）：{cell!r}")
    raise ReconcilePayloadError(f"通行记录格类型不支持：{type(cell).__name__}={cell!r}")


def _extract_entry_ids(raw: dict[str, Any]) -> list[str]:
    for key in ENTRY_ID_KEYS:
        if key in raw and raw[key] is not None:
            value = raw[key]
            if not isinstance(value, list):
                raise ReconcilePayloadError(f"入线顺序字段 {key!r} 必须是送检号数组")
            ids: list[str] = []
            for pos, item in enumerate(value):
                if item is None:
                    raise ReconcilePayloadError(f"入线顺序第 {pos + 1} 个单号为空；入线顺序必须全部填写")
                if isinstance(item, str):
                    text = item.strip()
                elif isinstance(item, (int, float)) and not isinstance(item, bool):
                    text = str(item)
                else:
                    raise ReconcilePayloadError(f"入线顺序第 {pos + 1} 个单号类型不支持：{item!r}")
                if not text:
                    raise ReconcilePayloadError(f"入线顺序第 {pos + 1} 个单号为空字符串")
                ids.append(text)
            return ids
    raise ReconcilePayloadError(
        "缺少入线顺序送检号列表：请提供 submission_ids（按入线顺序，1..50 个已终判送检号）"
    )


def _extract_lanes_raw(raw: dict[str, Any]) -> dict[str, list[Any]]:
    """从多种请求形态中取出 ``规范道键 -> 原始格列表``（未做格规范化）。"""
    lanes: dict[str, list[Any]] = {lane: [] for lane in LANES}
    found_container = False

    def absorb(key: Any, value: Any) -> None:
        canon = _canonical_lane_key(key)
        if canon is None:
            return
        if not isinstance(value, list):
            raise ReconcilePayloadError(f"出料道 {key!r} 的通行记录必须是数组")
        lanes[canon].extend(value)

    # 形态一：lanes / lane_records / 通行记录 等容器（dict 或 [{lane, records}]）。
    for container_key in LANES_CONTAINER_KEYS:
        if container_key not in raw or raw[container_key] is None:
            continue
        container = raw[container_key]
        if isinstance(container, dict):
            found_container = True
            for lane_key, records in container.items():
                absorb(lane_key, records)
        elif isinstance(container, list):
            found_container = True
            for item in container:
                if not isinstance(item, dict):
                    raise ReconcilePayloadError(
                        f"{container_key} 列表项必须是 {{lane, records}} 对象：{item!r}"
                    )
                lane_key = item.get("lane") or item.get("lane_name") or item.get("track") or item.get("道")
                records = None
                for records_key in ("records", "cells", "entries", "pass_records", "通行记录", "记录"):
                    if records_key in item and item[records_key] is not None:
                        records = item[records_key]
                        break
                if records is None:
                    # 允许显式空数组：{"lane": "manual", "records": []}
                    if any(k in item for k in ("records", "cells", "entries", "pass_records", "通行记录", "记录")):
                        records = []
                    else:
                        raise ReconcilePayloadError(f"车道记录对象缺少 records/cells：{item!r}")
                absorb(lane_key, records)
        else:
            raise ReconcilePayloadError(f"{container_key} 必须是对象（道名->记录数组）或数组")

    # 形态二：顶层直接放 pass/reject/manual（或中文道名）的记录数组。
    for key, value in raw.items():
        if key in ENTRY_ID_KEYS or key in LANES_CONTAINER_KEYS:
            continue
        canon = _canonical_lane_key(key)
        if canon is not None and isinstance(value, list):
            absorb(key, value)

    if not found_container and not any(lanes.values()):
        # 允许三道全空（整批没有任何通行格）——但那样格数=0≠N，会走冲突；
        # 这里不报错，交给对应校验给出明确冲突。
        pass
    return lanes


def normalize_lane_payload(raw: Any) -> dict[str, Any]:
    """把任意受支持的请求体规范化为 ``{"submission_ids": [...], "lanes": {canon: [str|None]}}``。"""
    if not isinstance(raw, dict):
        raise ReconcilePayloadError("请求体必须是 JSON 对象")
    entry_ids = _extract_entry_ids(raw)
    if not entry_ids:
        raise ReconcilePayloadError("入线顺序送检号列表不能为空（每批至少 1 件、最多 50 件）")
    if len(entry_ids) > 50:
        raise ReconcilePayloadError(f"每批最多核对 50 个送检号，实际 {len(entry_ids)} 个")
    if len(set(entry_ids)) != len(entry_ids):
        dupes = sorted({sid for sid in entry_ids if entry_ids.count(sid) > 1})
        raise ReconcilePayloadError(f"入线顺序中送检号重复：{dupes}；一件工件在入线序列中只能出现一次")

    raw_lanes = _extract_lanes_raw(raw)
    lanes: dict[str, list[Optional[str]]] = {}
    for lane in LANES:
        lanes[lane] = [_coerce_cell(cell) for cell in raw_lanes.get(lane, [])]
    return {"submission_ids": entry_ids, "lanes": lanes}


# --------------------------------------------------------------------------- #
# 约束求解：前向 DP（可达状态 + 解数）+ 后向 DP（可完成性）+ 单解回溯
# --------------------------------------------------------------------------- #
def _solve(
    entry_ids: list[str], lane_pins: dict[str, list[Optional[int]]]
) -> Optional[tuple[int, dict[int, set[str]], list[str]]]:
    """返回 ``(合法对应总数, {入线下标 i: 可能道集合}, 一组具体分配 w)``；零解返回 None。"""
    n = len(entry_ids)
    lane_index = {lane: pos for pos, lane in enumerate(LANES)}
    m = {lane: len(lane_pins[lane]) for lane in LANES}
    end_state = (m[LANE_PASS], m[LANE_REJECT], m[LANE_MANUAL])

    def compatible(lane: str, state: tuple[int, int, int], entry_i: int) -> bool:
        """把入线第 entry_i 件分到 lane、消费该道当前第 state[li] 格是否满足钉格。"""
        li = lane_index[lane]
        cell_pos = state[li]
        if cell_pos >= m[lane]:
            return False
        pin = lane_pins[lane][cell_pos]
        return pin is None or pin == entry_i

    def next_state(state: tuple[int, int, int], lane: str) -> tuple[int, int, int]:
        ns = list(state)
        ns[lane_index[lane]] += 1
        return (ns[0], ns[1], ns[2])

    # 前向 DP：fw[i] = 处理完前 i 件后，各道已消费格数状态 -> 路径数。
    fw: list[dict[tuple[int, int, int], int]] = [dict() for _ in range(n + 1)]
    fw[0][(0, 0, 0)] = 1
    # parent[(layer, state)] = (上一层状态, 本层选中的道)，用于回溯一组具体对应。
    parent: dict[tuple[int, tuple[int, int, int]], tuple[tuple[int, int, int], str]] = {}

    for i in range(n):
        for state, ways in fw[i].items():
            for lane in LANES:
                if not compatible(lane, state, i):
                    continue
                ns = next_state(state, lane)
                fw[i + 1][ns] = fw[i + 1].get(ns, 0) + ways
                if (i + 1, ns) not in parent:
                    parent[(i + 1, ns)] = (state, lane)

    total_solutions = fw[n].get(end_state, 0)
    if total_solutions == 0:
        return None

    # 后向 DP：bw[i] = 在边界 i（已处理 i 件）处，存在完整后缀的状态集合。
    bw: list[set[tuple[int, int, int]]] = [set() for _ in range(n + 1)]
    bw[n].add(end_state)
    for i in range(n - 1, -1, -1):
        for state in fw[i].keys():
            for lane in LANES:
                if not compatible(lane, state, i):
                    continue
                if next_state(state, lane) in bw[i + 1]:
                    bw[i].add(state)
                    break

    possible: dict[int, set[str]] = {}
    for i in range(n):
        poss: set[str] = set()
        for state in fw[i].keys():
            for lane in LANES:
                if compatible(lane, state, i) and next_state(state, lane) in bw[i + 1]:
                    poss.add(lane)
        possible[i] = poss

    # 回溯第一组合法对应（每个状态的首见前驱即一条合法路径）。
    assignment: list[str] = [""] * n
    state = end_state
    for i in range(n - 1, -1, -1):
        old_state, lane = parent[(i + 1, state)]
        assignment[i] = lane
        state = old_state
    return total_solutions, possible, assignment


# --------------------------------------------------------------------------- #
# 结果装配
# --------------------------------------------------------------------------- #
def _lane_echo(lanes: dict[str, list[Optional[str]]]) -> dict[str, Any]:
    echo: dict[str, Any] = {}
    for lane in LANES:
        cells = lanes.get(lane, []) or []
        echo[lane] = {
            "lane_cn": LANE_CN[lane],
            "cell_count": len(cells),
            "read_count": sum(1 for c in cells if c is not None),
            "blank_count": sum(1 for c in cells if c is None),
            "blank_positions": [pos for pos, c in enumerate(cells) if c is None],
            "entries": cells,
        }
    return echo


def _conflict_body(
    entry_ids: list[str],
    lanes: dict[str, list[Optional[str]]],
    conflicts: list[Conflict],
    *,
    reason: str = "lane_records_cannot_match_batch",
    message: str = "通行记录与入线顺序无法对应到全批工件，请核对道内顺序、漏读格与单号。",
) -> dict[str, Any]:
    return {
        "check_status": "conflict",
        "reason": reason,
        "message": message,
        "checked_at": now_iso(),
        "batch_size": len(entry_ids),
        "lane_records": _lane_echo(lanes),
        "conflict_count": len(conflicts),
        "conflicts": [c.to_dict() for c in conflicts],
        "items": [],
        "summary": None,
    }


def analyze_reconciliation(
    entry_ids: list[str],
    lanes: dict[str, list[Optional[str]]],
    verdicts: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """纯核对逻辑。

    ``verdicts`` 必须包含每个 entry_id 的终判：
    ``{"destination": "pass|reject|manual", "status": ..., "decision_source": ...}``。
    调用方（``run_reconciliation``）负责先保证终判齐全；本函数假设齐全。
    """
    n = len(entry_ids)
    lanes = {lane: list(lanes.get(lane, []) or []) for lane in LANES}
    conflicts: list[Conflict] = []

    index_of = {sid: i for i, sid in enumerate(entry_ids)}

    # 1) 批外单号：道格里出现了入线批次里没有的送检号。
    lane_pins: dict[str, list[Optional[int]]] = {}
    pin_occurrences: dict[int, list[dict[str, Any]]] = {}
    for lane in LANES:
        pins: list[Optional[int]] = []
        for pos, cell_id in enumerate(lanes[lane]):
            if cell_id is None:
                pins.append(None)
                continue
            entry_i = index_of.get(cell_id)
            if entry_i is None:
                conflicts.append(
                    Conflict(
                        code="lane_id_not_in_batch",
                        message=f"{LANE_CN[lane]}第 {pos + 1} 格的送检号 {cell_id} 不在入线批次中",
                        details={
                            "lane": lane,
                            "lane_cn": LANE_CN[lane],
                            "position": pos,
                            "position_1based": pos + 1,
                            "submission_id": cell_id,
                        },
                    )
                )
                pins.append(None)  # 批外号不参与求解
                continue
            pins.append(entry_i)
            pin_occurrences.setdefault(entry_i, []).append(
                {"lane": lane, "lane_cn": LANE_CN[lane], "position": pos, "position_1based": pos + 1,
                 "submission_id": cell_id}
            )
        lane_pins[lane] = pins

    # 2) 同一送检号被多个道格钉住（同道重复或跨道重复）：一件只过一道。
    for entry_i, occurrences in pin_occurrences.items():
        if len(occurrences) > 1:
            sid = entry_ids[entry_i]
            conflicts.append(
                Conflict(
                    code="duplicate_lane_read",
                    message=f"送检号 {sid} 在通行记录中出现 {len(occurrences)} 次（每件只过一道、同道不超车）",
                    details={"submission_id": sid, "entry_index": entry_i, "occurrences": occurrences},
                )
            )

    # 3) 格数必须与批件数一致（每个道格对应一件实际通过的工件，含漏读空格）。
    per_lane_counts = {lane: len(lanes[lane]) for lane in LANES}
    total_cells = sum(per_lane_counts.values())
    if total_cells != n:
        conflicts.append(
            Conflict(
                code="lane_cell_count_mismatch",
                message=(
                    f"三道通行格总数 {total_cells} 与入线批件数 {n} 不一致"
                    "（漏读格也必须保留为空位；每件只过一道）"
                ),
                details={
                    "batch_size": n,
                    "lane_cell_total": total_cells,
                    "per_lane_cell_count": per_lane_counts,
                    "missing_cells": max(0, n - total_cells),
                    "extra_cells": max(0, total_cells - n),
                },
            )
        )

    if conflicts:
        return _conflict_body(entry_ids, lanes, conflicts)

    # 4) 约束求解（锚点顺序矛盾等会在这里表现为零解）。
    solved = _solve(entry_ids, lane_pins)
    if solved is None:
        anchor_summary = []
        for lane in LANES:
            anchors = [
                {"position": pos, "position_1based": pos + 1,
                 "submission_id": entry_ids[pin], "entry_index": pin}
                for pos, pin in enumerate(lane_pins[lane])
                if pin is not None
            ]
            if anchors:
                anchor_summary.append({"lane": lane, "lane_cn": LANE_CN[lane], "anchors": anchors})
        conflicts.append(
            Conflict(
                code="no_valid_reconstruction",
                message=(
                    "按“入线顺序 + 同道不超车 + 钉格一致”无法把通行记录对应回全批工件"
                    "（常见原因：同一道内读到的单号顺序与入线顺序矛盾，或锚点位置冲突）"
                ),
                details={"per_lane_cell_count": per_lane_counts, "anchor_summary": anchor_summary},
            )
        )
        return _conflict_body(
            entry_ids, lanes, conflicts,
            reason="no_valid_reconstruction",
            message="通行记录在给定顺序约束下无解，无法推断各件可能出料道。",
        )

    total_solutions, possible, assignment = solved

    # 5) 与网关终判逐件核对。
    items: list[dict[str, Any]] = []
    wrong_items: list[dict[str, Any]] = []
    ambiguous_count = 0
    unique_count = 0
    for i, sid in enumerate(entry_ids):
        verdict = verdicts[sid]
        gw = verdict["destination"]
        poss = sorted(possible.get(i, set()), key=LANES.index)
        is_wrong = gw not in poss
        is_ambiguous = len(poss) > 1
        if is_wrong:
            finding = "all_possible_destinations_disagree_with_gateway_verdict"
            finding_cn = "所有可能去向均与网关终判不符：确认错道"
        elif is_ambiguous:
            finding = "gateway_verdict_among_multiple_possibilities"
            finding_cn = "存在多种可能去向，网关终判在其中：记录多解，不能判错"
            ambiguous_count += 1
        else:
            finding = "unique_possible_destination_matches_verdict"
            finding_cn = "通行记录唯一指向该道，且与网关终判一致"
            unique_count += 1

        item = {
            "index": i,
            "submission_id": sid,
            "gateway_destination": gw,
            "gateway_destination_cn": DESTINATION_CN.get(gw) if gw else None,
            "decision_source": verdict.get("decision_source"),
            "decision_source_cn": SOURCE_CN.get(verdict.get("decision_source")) if verdict.get("decision_source") else None,
            "possible_destinations": poss,
            "possible_destinations_cn": [LANE_CN[l] if l in LANE_CN else DESTINATION_CN.get(l, l) for l in poss],
            "possible_destination_count": len(poss),
            "ambiguous": is_ambiguous,
            "wrong_lane": is_wrong,
            "finding": finding,
            "finding_cn": finding_cn,
            "reconstructed_lane": assignment[i],
            "reconstructed_lane_cn": LANE_CN.get(assignment[i]),
        }
        items.append(item)
        if is_wrong:
            wrong_items.append(item)

    # 6) 一组具体还原：把漏读空格按该解补出单号（直接回答“漏读的那一格是谁”）。
    reconstruction: dict[str, list[str]] = {lane: [] for lane in LANES}
    blank_fills: list[dict[str, Any]] = []
    for i, lane in enumerate(assignment):
        reconstruction[lane].append(entry_ids[i])
    for lane in LANES:
        for pos, cell_id in enumerate(lanes[lane]):
            if cell_id is None:
                # 在回溯解中找到该道第 pos 个被分配的入线件。
                consumed = -1
                for i, assigned_lane in enumerate(assignment):
                    if assigned_lane == lane:
                        consumed += 1
                        if consumed == pos:
                            blank_fills.append(
                                {
                                    "lane": lane,
                                    "lane_cn": LANE_CN[lane],
                                    "position": pos,
                                    "position_1based": pos + 1,
                                    "inferred_submission_id": entry_ids[i],
                                    "entry_index": i,
                                }
                            )
                            break

    return {
        "check_status": "ok",
        "reason": "reconciled",
        "message": (
            f"核对完成：{n} 件中确认错道 {len(wrong_items)} 件，"
            f"多解（记录不唯一）{ambiguous_count} 件，唯一且一致 {unique_count} 件；"
            f"通行记录共有 {total_solutions} 种合法对应（计数未截断）。"
        ),
        "checked_at": now_iso(),
        "batch_size": n,
        "lane_records": _lane_echo(lanes),
        "summary": {
            "total": n,
            "confirmed_wrong_lane": len(wrong_items),
            "ambiguous": ambiguous_count,
            "unique_consistent": unique_count,
            "consistent_or_ambiguous": n - len(wrong_items),
            "solution_count": total_solutions,
            "blank_cell_count": sum(1 for lane in LANES for c in lanes[lane] if c is None),
            "blank_filled_count": len(blank_fills),
        },
        "items": items,
        "wrong_lane_items": wrong_items,
        "blank_fills": blank_fills,
        "reconstruction": reconstruction,
        "conflicts": [],
    }


async def run_reconciliation(engine: Any, entry_ids: list[str], lanes: dict[str, list[Optional[str]]]) -> dict[str, Any]:
    """从引擎取终判并执行核对；返回三种状态之一的响应体。"""
    verdicts = await engine.verdicts_for(entry_ids)

    missing: list[dict[str, Any]] = []
    verdict_map: dict[str, dict[str, Any]] = {}
    for sid in entry_ids:
        verdict = verdicts.get(sid)
        if verdict is None:
            missing.append(
                {
                    "submission_id": sid,
                    "reason": "unknown",
                    "message": "网关中查不到该送检号（可能未经过本网关或已被记录淘汰）",
                }
            )
            continue
        is_terminal = verdict.get("status") in ("decided", "manual")
        if not is_terminal or not verdict.get("destination"):
            missing.append(
                {
                    "submission_id": sid,
                    "reason": "not_terminal",
                    "status": verdict.get("status"),
                    "destination": verdict.get("destination"),
                    "message": "该送检号在网关中尚无终判（仍在处理中），不能参与核对",
                }
            )
            continue
        verdict_map[sid] = verdict

    if missing:
        return {
            "check_status": "rejected",
            "reason": "missing_final_verdicts",
            "message": (
                f"整批退回：{len(missing)} 个送检号查不到网关终判，"
                "请确认单号均来自本网关且已终判（decided/manual）后重新提交。"
            ),
            "checked_at": now_iso(),
            "batch_size": len(entry_ids),
            "missing_final_verdicts": missing,
            "submission_ids": list(entry_ids),
        }

    return analyze_reconciliation(entry_ids, lanes, verdict_map)
