"""岔口漏读核对 API（POST /api/reconcile）测试。

分两层：
1. 纯算法层：规范化 + DP 推断，并用暴力枚举对拍随机小实例，验证
   “所有可能去向”集合与解数完全一致；覆盖漏读错道 / 多解 / 无解。
2. HTTP/ASGI 层：TestClient 走完整 FastAPI 链路，用真实网关终判
   （清晰 pass / 清晰 reject / 超时 manual / 模糊件精检 reject）核对。

运行：
    HOME=/tmp/home python3 -m pytest tests/test_reconcile.py -q
"""
from __future__ import annotations

import itertools
import random
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.reconcile import (
    LANES,
    analyze_reconciliation,
    normalize_lane_payload,
)

CLEAR_PASS = {"scratch_length_mm": 0.05, "brightness_diff": 5.0}
CLEAR_REJECT = {"scratch_length_mm": 1.2, "brightness_diff": 60.0}
AMBIGUOUS = {"scratch_length_mm": 0.5, "brightness_diff": 25.0}


# --------------------------------------------------------------------------- #
# 纯算法工具
# --------------------------------------------------------------------------- #
def _verdicts(ids: list[str], dest: str = "pass") -> dict[str, dict[str, Any]]:
    return {
        sid: {"destination": dest, "status": "decided", "decision_source": "coarse"}
        for sid in ids
    }


def _bruteforce(
    entry_ids: list[str], lanes: dict[str, list[str | None]]
) -> tuple[int, dict[int, set[str]], list[list[str]]]:
    """枚举所有道序列 w（长度 N，每位置三选一），按格顺序做钉格/计数校验。"""
    n = len(entry_ids)
    index_of = {sid: i for i, sid in enumerate(entry_ids)}
    pins = {
        lane: [None if c is None else index_of[c] for c in cells]
        for lane, cells in lanes.items()
    }
    m = {lane: len(lanes[lane]) for lane in LANES}
    solutions: list[list[str]] = []
    for word in itertools.product(LANES, repeat=n):
        counts = {lane: 0 for lane in LANES}
        ok = True
        for i, lane in enumerate(word):
            pos = counts[lane]
            if pos >= m[lane]:
                ok = False
                break
            pin = pins[lane][pos]
            if pin is not None and pin != i:
                ok = False
                break
            counts[lane] += 1
        if ok and counts == m:
            solutions.append(list(word))
    possible: dict[int, set[str]] = {i: set() for i in range(n)}
    for word in solutions:
        for i, lane in enumerate(word):
            possible[i].add(lane)
    return len(solutions), possible, solutions


# --------------------------------------------------------------------------- #
# 请求规范化
# --------------------------------------------------------------------------- #
def test_normalize_canonical_and_blank_variants() -> None:
    raw = {
        "submission_ids": ["A", "B", "C"],
        "lanes": {
            "pass": ["A", "", None, {"submission_id": "C"}],
            "reject": [{"id": "B"}],
            "manual": [],
        },
    }
    norm = normalize_lane_payload(raw)
    assert norm["submission_ids"] == ["A", "B", "C"]
    assert norm["lanes"]["pass"] == ["A", None, None, "C"]
    assert norm["lanes"]["reject"] == ["B"]
    assert norm["lanes"]["manual"] == []


def test_normalize_chinese_and_flat_aliases() -> None:
    raw = {
        "入线顺序": ["A", "B", "C", "D"],
        "放行道": ["A", " "],
        "剔除道": ["D"],
        "转人工道": ["C"],
    }
    norm = normalize_lane_payload(raw)
    assert norm["submission_ids"] == ["A", "B", "C", "D"]
    assert norm["lanes"]["pass"] == ["A", None]
    assert norm["lanes"]["reject"] == ["D"]
    assert norm["lanes"]["manual"] == ["C"]

    raw2 = {"entry_ids": ["A", "B"], "pass_lane": ["A"], "reject_lane": [None, "B"], "manual_lane": []}
    norm2 = normalize_lane_payload(raw2)
    assert norm2["lanes"]["pass"] == ["A"]
    assert norm2["lanes"]["reject"] == [None, "B"]


def test_normalize_lanes_as_list_of_objects() -> None:
    raw = {
        "submission_ids": ["A", "B"],
        "lane_records": [
            {"lane": "放行", "records": ["A"]},
            {"lane": "剔除", "cells": [None, "B"]},
            {"lane": "转人工", "records": []},
        ],
    }
    norm = normalize_lane_payload(raw)
    assert norm["lanes"]["pass"] == ["A"]
    assert norm["lanes"]["reject"] == [None, "B"]
    assert norm["lanes"]["manual"] == []


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"submission_ids": []},
        {"submission_ids": ["A", "A"]},
        {"submission_ids": [f"INS-{i}" for i in range(51)]},
        {"submission_ids": ["A"], "lanes": {"pass": "NOT-A-LIST"}},
        {"submission_ids": "A"},
    ],
)
def test_normalize_rejects_malformed(raw: Any) -> None:
    with pytest.raises(ValueError):
        normalize_lane_payload(raw)


# --------------------------------------------------------------------------- #
# 三个重点场景（纯算法，合成终判）
# --------------------------------------------------------------------------- #
def test_scenario_missed_read_confirmed_wrong_lane() -> None:
    """漏读一格 + 其他钉格唯一还原：B 被推断进放行道，网关终判却是剔除 -> 错道。"""
    ids = ["INS-A", "INS-B", "INS-C", "INS-D"]
    verdicts = _verdicts(ids)
    verdicts["INS-B"]["destination"] = "reject"
    verdicts["INS-C"]["destination"] = "manual"
    verdicts["INS-D"]["destination"] = "reject"
    lanes = {"pass": ["INS-A", None], "reject": ["INS-D"], "manual": ["INS-C"]}

    result = analyze_reconciliation(ids, lanes, verdicts)
    assert result["check_status"] == "ok"
    assert result["summary"]["solution_count"] == 1
    assert result["summary"]["confirmed_wrong_lane"] == 1
    assert result["summary"]["ambiguous"] == 0

    by_id = {it["submission_id"]: it for it in result["items"]}
    assert by_id["INS-B"]["wrong_lane"] is True
    assert by_id["INS-B"]["possible_destinations"] == ["pass"]
    assert by_id["INS-B"]["finding"] == "all_possible_destinations_disagree_with_gateway_verdict"
    for sid in ("INS-A", "INS-C", "INS-D"):
        assert by_id[sid]["wrong_lane"] is False

    # 漏读格被唯一补出：放行道第 2 格（position=1）= INS-B
    assert result["blank_fills"] == [
        {"lane": "pass", "lane_cn": "放行道", "position": 1, "position_1based": 2,
         "inferred_submission_id": "INS-B", "entry_index": 1}
    ]
    assert result["reconstruction"]["pass"] == ["INS-A", "INS-B"]
    assert [w["submission_id"] for w in result["wrong_lane_items"]] == ["INS-B"]


def test_scenario_multiple_solutions_verdict_inside_possibilities() -> None:
    """两个空格产生 2 种对应；B/C 多解，但网关终判都在可能集合内 -> 不判错。"""
    ids = ["INS-A", "INS-B", "INS-C", "INS-D"]
    verdicts = _verdicts(ids)
    verdicts["INS-B"]["destination"] = "reject"
    verdicts["INS-C"]["destination"] = "reject"
    verdicts["INS-D"]["destination"] = "reject"
    lanes = {"pass": ["INS-A", None], "reject": [None, "INS-D"], "manual": []}

    result = analyze_reconciliation(ids, lanes, verdicts)
    assert result["check_status"] == "ok"
    assert result["summary"]["solution_count"] == 2
    assert result["summary"]["confirmed_wrong_lane"] == 0
    assert result["summary"]["ambiguous"] == 2

    by_id = {it["submission_id"]: it for it in result["items"]}
    assert by_id["INS-A"]["possible_destinations"] == ["pass"]
    assert by_id["INS-D"]["possible_destinations"] == ["reject"]
    assert by_id["INS-B"]["possible_destinations"] == ["pass", "reject"]
    assert by_id["INS-C"]["possible_destinations"] == ["pass", "reject"]
    assert by_id["INS-B"]["ambiguous"] is True
    assert by_id["INS-B"]["wrong_lane"] is False


def test_multi_solution_can_still_be_wrong_when_verdict_outside_set() -> None:
    """多解不豁免错道：B 的可能集 {pass,reject}，网关却终判 manual（manual 道 0 格）。"""
    ids = ["INS-A", "INS-B", "INS-C", "INS-D"]
    verdicts = _verdicts(ids)
    verdicts["INS-B"]["destination"] = "manual"
    verdicts["INS-C"]["destination"] = "reject"
    verdicts["INS-D"]["destination"] = "reject"
    lanes = {"pass": ["INS-A", None], "reject": [None, "INS-D"], "manual": []}
    result = analyze_reconciliation(ids, lanes, verdicts)
    assert result["summary"]["solution_count"] == 2
    assert result["summary"]["confirmed_wrong_lane"] == 1
    assert result["items"][1]["wrong_lane"] is True
    assert result["items"][1]["possible_destinations"] == ["pass", "reject"]


@pytest.mark.parametrize(
    "ids,lanes,expected_codes",
    [
        # 格数总数 != 批件数
        (["A", "B", "C", "D"],
         {"pass": ["A"], "reject": ["B"], "manual": ["C"]},
         ["lane_cell_count_mismatch"]),
        # 同道内钉点下标逆序：pass=[C(idx2), A(idx0)] 不可能
        (["A", "B", "C"],
         {"pass": ["C", "A"], "reject": [], "manual": ["B"]},
         ["no_valid_reconstruction"]),
        # 批外单号
        (["A", "B"],
         {"pass": ["A", "X"], "reject": ["B"], "manual": []},
         ["lane_id_not_in_batch", "lane_cell_count_mismatch"]),
        # 同一单号跨道重复
        (["A", "B"],
         {"pass": ["A"], "reject": ["A", "B"], "manual": []},
         ["duplicate_lane_read", "lane_cell_count_mismatch"]),
        # 同一道内重复读数
        (["A", "B"],
         {"pass": ["A", "A"], "reject": ["B"], "manual": []},
         ["duplicate_lane_read", "lane_cell_count_mismatch"]),
    ],
)
def test_scenario_conflicts(ids: list[str], lanes: dict[str, list[str | None]], expected_codes: list[str]) -> None:
    result = analyze_reconciliation(ids, lanes, _verdicts(ids))
    assert result["check_status"] == "conflict"
    codes = {c["code"] for c in result["conflicts"]}
    for code in expected_codes:
        assert code in codes, f"期望冲突码 {code}，实际 {codes}"


def test_all_blank_equal_lanes_every_piece_can_use_every_lane() -> None:
    ids = ["A", "B", "C"]
    lanes = {"pass": [None], "reject": [None], "manual": [None]}
    result = analyze_reconciliation(ids, lanes, _verdicts(ids, "pass"))
    assert result["summary"]["solution_count"] == 6  # 3! 种道分配
    for item in result["items"]:
        assert item["possible_destinations"] == ["pass", "reject", "manual"]
        assert item["ambiguous"] is True
    # 网关终判 pass 仍在可能集合内 -> 无错道
    assert result["summary"]["confirmed_wrong_lane"] == 0


# --------------------------------------------------------------------------- #
# DP 与暴力枚举对拍（随机小实例，含空格/钉点/不等道格数）
# --------------------------------------------------------------------------- #
def test_dp_matches_bruteforce_random_cases() -> None:
    rng = random.Random(20261203)
    for case in range(300):
        n = rng.randint(1, 7)
        ids = [f"P{i}" for i in range(n)]
        # 随机把 N 个格子分配到三道（每格要么空格，要么钉一个随机单号）。
        cells_per_lane = {lane: rng.randint(0, n) for lane in LANES}
        # 控制总格数：先随机长度，再以概率把某些格钉成单号。
        lanes: dict[str, list[str | None]] = {}
        for lane in LANES:
            cells: list[str | None] = []
            for _ in range(cells_per_lane[lane]):
                if rng.random() < 0.55:
                    cells.append(rng.choice(ids))
                else:
                    cells.append(None)
            lanes[lane] = cells

        bf_count, bf_possible, _ = _bruteforce(ids, lanes)
        result = analyze_reconciliation(ids, lanes, _verdicts(ids))

        total_cells = sum(len(lanes[l]) for l in LANES)
        has_hard_conflict = result["check_status"] == "conflict"
        if total_cells != n:
            assert has_hard_conflict
            continue
        # 格数相等但可能有批外/重复钉点 -> conflict；暴力枚举也必然无解或口径不同，
        # 这里只对“结构干净”的实例做 DP/暴力对拍。
        pinned = [c for lane in LANES for c in lanes[lane] if c is not None]
        if len(set(pinned)) != len(pinned) or any(c not in ids for c in pinned):
            assert has_hard_conflict
            continue

        assert result["check_status"] == "ok" or bf_count == 0
        if bf_count == 0:
            # 结构干净但锚点顺序矛盾 -> DP 必须报无解冲突。
            assert result["check_status"] == "conflict"
            assert any(c["code"] == "no_valid_reconstruction" for c in result["conflicts"])
            continue

        assert result["check_status"] == "ok", f"case {case}: {result['conflicts']}"
        assert result["summary"]["solution_count"] == bf_count, (
            f"case {case} count dp={result['summary']['solution_count']} bf={bf_count} lanes={lanes}"
        )
        for i, sid in enumerate(ids):
            dp_poss = set(result["items"][i]["possible_destinations"])
            assert dp_poss == bf_possible[i], (
                f"case {case} piece {sid}: dp={dp_poss} bf={bf_possible[i]} lanes={lanes}"
            )
        # 回溯给出的具体还原必须是一组合法解。
        recon = result["reconstruction"]
        assert sorted(x for lane in LANES for x in recon[lane]) == sorted(ids)


# --------------------------------------------------------------------------- #
# HTTP / ASGI 层
# --------------------------------------------------------------------------- #
@pytest.fixture
def client() -> Any:
    with TestClient(app) as test_client:
        yield test_client


def _wait_terminal(client: TestClient, sid: str, timeout: float = 6.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        resp = client.get(f"/api/inspections/{sid}")
        assert resp.status_code == 200, resp.text
        last = resp.json()
        if last.get("status") in ("decided", "manual"):
            return last
        time.sleep(0.02)
    raise AssertionError(f"{sid} not terminal: {last!r}")


def test_openapi_exposes_reconcile_endpoint(client: TestClient) -> None:
    docs = client.get("/docs")
    assert docs.status_code == 200 and b"swagger" in docs.content.lower()
    spec = client.get("/openapi.json").json()
    assert "/api/reconcile" in spec["paths"]
    # /api/lane-check 是同一处理器的隐藏别名（不在 schema 中，HTTP 行为在
    # test_api_missed_read_wrong_lane_with_real_verdicts 中覆盖）。
    schema_ref = spec["paths"]["/api/reconcile"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    # 顶层 $ref 指向 LaneReconcileRequest（before-validator 不改变模型名）。
    assert "LaneReconcileRequest" in schema_ref.get("$ref", "")
    assert "LaneReconcileRequest" in spec["components"]["schemas"]


def test_api_missed_read_wrong_lane_with_real_verdicts(client: TestClient) -> None:
    # coarse=10ms；C 走精检 300ms 但 deadline=70ms -> 超时转人工。
    assert client.put(
        "/api/config",
        json={"coarse_duration_ms": 10, "fine_duration_ms": 300, "coarse_confidence_threshold": 0.75},
    ).status_code == 200

    a = client.post("/api/inspections", json={**CLEAR_PASS, "deadline_ms": 5000}).json()["submission_id"]
    b = client.post("/api/inspections", json={**CLEAR_REJECT, "deadline_ms": 5000}).json()["submission_id"]
    c = client.post("/api/inspections", json={**AMBIGUOUS, "deadline_ms": 70}).json()["submission_id"]
    d = client.post("/api/inspections", json={**CLEAR_REJECT, "deadline_ms": 5000}).json()["submission_id"]

    rec_a = _wait_terminal(client, a)
    rec_b = _wait_terminal(client, b)
    rec_c = _wait_terminal(client, c)
    rec_d = _wait_terminal(client, d)
    assert rec_a["destination"] == "pass"
    assert rec_b["destination"] == "reject"
    assert rec_c["destination"] == "manual" and rec_c["decision_source"] == "timeout"
    assert rec_d["destination"] == "reject"

    payload = {
        "submission_ids": [a, b, c, d],
        "lanes": {"pass": [a, None], "reject": [d], "manual": [c]},
    }
    resp = client.post("/api/reconcile", json=payload)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["check_status"] == "ok"
    assert body["summary"]["confirmed_wrong_lane"] == 1
    wrong = body["wrong_lane_items"]
    assert len(wrong) == 1 and wrong[0]["submission_id"] == b
    assert wrong[0]["gateway_destination"] == "reject"
    assert wrong[0]["possible_destinations"] == ["pass"]
    assert body["blank_fills"][0]["inferred_submission_id"] == b

    # 中文别名 + 空串漏读格 + 别名路径 /api/lane-check 得到同一结论。
    cn_payload = {
        "入线顺序": [a, b, c, d],
        "放行道": [a, ""],
        "剔除道": [d],
        "转人工道": [c],
    }
    resp2 = client.post("/api/lane-check", json=cn_payload)
    assert resp2.status_code == 200, resp2.text
    body2 = resp2.json()
    assert body2["summary"]["confirmed_wrong_lane"] == 1
    assert body2["wrong_lane_items"][0]["submission_id"] == b


def test_api_multiple_solutions_with_real_fine_verdicts(client: TestClient) -> None:
    assert client.put(
        "/api/config",
        json={"coarse_duration_ms": 5, "fine_duration_ms": 40, "coarse_confidence_threshold": 0.75},
    ).status_code == 200

    e = client.post("/api/inspections", json={**CLEAR_PASS, "deadline_ms": 5000}).json()["submission_id"]
    f = client.post("/api/inspections", json={**AMBIGUOUS, "deadline_ms": 5000}).json()["submission_id"]
    g = client.post("/api/inspections", json={**AMBIGUOUS, "deadline_ms": 5000}).json()["submission_id"]
    h = client.post("/api/inspections", json={**CLEAR_REJECT, "deadline_ms": 5000}).json()["submission_id"]
    for sid in (e, f, g, h):
        rec = _wait_terminal(client, sid)
        assert rec["destination"] in ("pass", "reject", "manual")
    # 模糊件在默认规则下精检结论为 reject（p_reject≈0.592）。
    assert _wait_terminal(client, f)["destination"] == "reject"
    assert _wait_terminal(client, g)["destination"] == "reject"

    payload = {
        "submission_ids": [e, f, g, h],
        "lanes": {"pass": [e, ""], "reject": ["", h], "manual": []},
    }
    resp = client.post("/api/reconcile", json=payload)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["summary"]["solution_count"] == 2
    assert body["summary"]["ambiguous"] == 2
    assert body["summary"]["confirmed_wrong_lane"] == 0
    by_id = {it["submission_id"]: it for it in body["items"]}
    assert by_id[f]["possible_destinations"] == ["pass", "reject"]
    assert by_id[g]["possible_destinations"] == ["pass", "reject"]


def test_api_conflict_returns_409_with_codes(client: TestClient) -> None:
    # 先造两件真实终判，保证通过缺终判检查、走到记录对应校验。
    client.put("/api/config", json={"coarse_duration_ms": 5, "fine_duration_ms": 20})
    sid1 = client.post("/api/inspections", json={**CLEAR_PASS, "deadline_ms": 5000}).json()["submission_id"]
    sid2 = client.post("/api/inspections", json={**CLEAR_REJECT, "deadline_ms": 5000}).json()["submission_id"]
    _wait_terminal(client, sid1)
    _wait_terminal(client, sid2)

    # 批次 2 件，但三道只填了 1 个格 -> 格数不符冲突（而非缺终判退回）。
    resp = client.post(
        "/api/reconcile",
        json={"submission_ids": [sid1, sid2], "lanes": {"pass": [sid1], "reject": [], "manual": []}},
    )
    assert resp.status_code == 409
    body = resp.json()
    assert body["check_status"] == "conflict"
    codes = {c["code"] for c in body["conflicts"]}
    assert "lane_cell_count_mismatch" in codes

    # 批外单号同样是冲突（该单号不在入线批次中）。
    resp2 = client.post(
        "/api/reconcile",
        json={"submission_ids": [sid1, sid2],
              "lanes": {"pass": [sid1, "INS-NOT-IN-BATCH"], "reject": [sid2], "manual": []}},
    )
    assert resp2.status_code == 409
    body2 = resp2.json()
    assert body2["check_status"] == "conflict"
    assert "lane_id_not_in_batch" in {c["code"] for c in body2["conflicts"]}


def test_api_missing_verdicts_batch_rejected_with_ids(client: TestClient) -> None:
    resp = client.post(
        "/api/reconcile",
        json={
            "submission_ids": ["INS-RECON-NOPE-1", "INS-RECON-NOPE-2"],
            "lanes": {"pass": [], "reject": [], "manual": []},
        },
    )
    assert resp.status_code == 409
    body = resp.json()
    assert body["check_status"] == "rejected"
    assert body["reason"] == "missing_final_verdicts"
    missing = {m["submission_id"]: m["reason"] for m in body["missing_final_verdicts"]}
    assert missing == {"INS-RECON-NOPE-1": "unknown", "INS-RECON-NOPE-2": "unknown"}


def test_api_processing_id_listed_as_not_terminal(client: TestClient) -> None:
    # 粗筛调慢，受理后立刻核对：该单仍 processing -> 整批退回且原因 not_terminal。
    client.put("/api/config", json={"coarse_duration_ms": 800, "fine_duration_ms": 20})
    sid = client.post(
        "/api/inspections", json={**AMBIGUOUS, "deadline_ms": 60000, "early_start": False}
    ).json()["submission_id"]
    resp = client.post(
        "/api/reconcile",
        json={"submission_ids": [sid, "INS-RECON-NOPE-X"], "lanes": {}},
    )
    assert resp.status_code == 409
    body = resp.json()
    assert body["check_status"] == "rejected"
    reasons = {m["submission_id"]: m["reason"] for m in body["missing_final_verdicts"]}
    assert reasons[sid] == "not_terminal"
    assert reasons["INS-RECON-NOPE-X"] == "unknown"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"submission_ids": []},
        {"submission_ids": [f"INS-{i}" for i in range(51)]},
        {"submission_ids": ["A", "A"]},
        {"submission_ids": ["A"], "lanes": {"pass": "nope"}},
    ],
)
def test_api_malformed_payload_422(client: TestClient, payload: dict[str, Any]) -> None:
    resp = client.post("/api/reconcile", json=payload)
    assert resp.status_code == 422, resp.text
