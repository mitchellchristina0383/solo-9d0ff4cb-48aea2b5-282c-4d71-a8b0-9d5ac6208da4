#!/usr/bin/env python3
"""岔口漏读核对 API（POST /api/reconcile）端到端实测（仅标准库）。

针对题目要求的三类自测场景，用真实网关终判（先经 /api/inspections 造批并等
终判）打真实 HTTP：

  S1 漏读下的错道：4 件入线 A(pass) / B(reject) / C(超时 manual) / D(reject)，
     通行记录 pass=[A, 漏读空格]、reject=[D]、manual=[C]；约束唯一还原
     空格=B 且 B 实际进放行道 -> 网关终判 reject 与所有可能去向不符 -> 确认错道。
  S2 多解：4 件 E(pass) / F(精检 reject) / G(精检 reject) / H(reject)，
     pass=[E, 空格]、reject=[空格, H]、manual=[]；共 2 种合法对应，F/G 各有
     {pass,reject} 两种可能，网关终判 reject 在可能集合内 -> 不判错、标多解。
  S3 无解/冲突：格数不符、同道锚点逆序零解、批外单号、跨道重复 -> HTTP 409
     check_status=conflict 且带冲突码；缺终判单号（未知 + 仍 processing）
     -> HTTP 409 check_status=rejected 并列出单号；结构非法 -> 422。

另验证：/openapi.json 含 /api/reconcile 与 LaneReconcileRequest；
中文字段别名 + 空串漏读格 + 别名路径 /api/lane-check 与规范形态结论一致。

用法：
  python3 scripts/verify_reconcile.py --base-url http://127.0.0.1:8000 \
      --json-out reports/reconcile_result.json
  docker compose --profile reconcile-verify up --build --abort-on-container-exit reconcile-verify

退出码：全部断言通过为 0，否则为 1。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Optional

# 复用同目录 verify_scenario.py 的零依赖 HTTP/报告/轮询工具。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from verify_scenario import (  # noqa: E402
    AMBIGUOUS,
    CLEAR_PASS,
    CLEAR_REJECT,
    Api,
    ApiError,
    Report,
    wait_terminal,
    wait_until,
)


def reconcile(api: Api, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """返回 (HTTP 状态码, 解析后的响应体)；4xx 也不抛。"""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        api.base_url + "/api/reconcile",
        data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def reconcile_path(api: Api, path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """同 reconcile，但可指定路径（用于 /api/lane-check 别名）。"""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        api.base_url + path,
        data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def post_batch(
    api: Api, features: dict[str, float], deadline_ms: int, early: bool = False
) -> str:
    body = {**features, "deadline_ms": deadline_ms, "early_start": early}
    return api.post("/api/inspections", body)["submission_id"]


def item_by_id(body: dict[str, Any], sid: str) -> dict[str, Any]:
    return next(it for it in body["items"] if it["submission_id"] == sid)


def main() -> int:
    parser = argparse.ArgumentParser(description="岔口漏读核对 API 端到端实测")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args()

    api = Api(args.base_url)
    rep = Report()
    t_wall0 = time.monotonic()

    # ------------------------------------------------------------- 0. 就绪 / schema
    rep.section_start("0. 服务就绪与 OpenAPI 暴露核对接口")
    health = wait_until(lambda: _safe_health(api), timeout=15.0, label="health")
    rep.check("GET /health 返回 ok", health and health.get("status") == "ok",
              json.dumps(health, ensure_ascii=False))
    spec = api.get("/openapi.json")
    rep.check("OpenAPI 含 POST /api/reconcile",
              "/api/reconcile" in spec.get("paths", {}),
              "paths=" + ",".join(sorted(spec.get("paths", {}).keys())))
    rep.check("OpenAPI 组件含 LaneReconcileRequest schema",
              "LaneReconcileRequest" in spec.get("components", {}).get("schemas", {}), "")
    try:
        with urllib.request.urlopen(args.base_url.rstrip("/") + "/docs", timeout=5) as resp:
            docs_ok = resp.status == 200 and b"swagger" in resp.read(20000).lower()
    except Exception as exc:  # noqa: BLE001
        docs_ok = False
        print("  /docs 访问异常:", exc)
    rep.check("GET /docs Swagger 页面可访问", docs_ok)

    # ------------------------------------------------------------- S1 漏读错道
    rep.section_start("S1. 漏读一格 -> 唯一还原 -> 确认错道（题目主场景）")
    # 粗筛 10ms；C 的精检 300ms，时限 70ms -> C 必然超时转人工。
    api.put("/api/config",
            {"coarse_duration_ms": 10, "fine_duration_ms": 300,
             "coarse_confidence_threshold": 0.75, "early_start_default": False})

    sid_a = post_batch(api, CLEAR_PASS, 5000)          # 网关终判 pass（粗筛）
    sid_b = post_batch(api, CLEAR_REJECT, 5000)        # 网关终判 reject（粗筛）——被错道件
    sid_c = post_batch(api, AMBIGUOUS, 70)             # 网关终判 manual（超时）
    sid_d = post_batch(api, CLEAR_REJECT, 5000)        # 网关终判 reject（粗筛）

    rec_a = wait_terminal(api, sid_a)
    rec_b = wait_terminal(api, sid_b)
    rec_c = wait_terminal(api, sid_c)
    rec_d = wait_terminal(api, sid_d)
    rep.check("S1 批 A 真实终判 pass/coarse",
              rec_a["destination"] == "pass" and rec_a["decision_source"] == "coarse",
              f"{sid_a} -> {rec_a['destination']}/{rec_a['decision_source']}")
    rep.check("S1 批 B 真实终判 reject/coarse（核对对象）",
              rec_b["destination"] == "reject" and rec_b["decision_source"] == "coarse",
              f"{sid_b} -> {rec_b['destination']}/{rec_b['decision_source']}")
    rep.check("S1 批 C 真实终判 manual/timeout",
              rec_c["destination"] == "manual" and rec_c["decision_source"] == "timeout",
              f"{sid_c} -> {rec_c['destination']}/{rec_c['decision_source']}")
    rep.check("S1 批 D 真实终判 reject/coarse",
              rec_d["destination"] == "reject",
              f"{sid_d} -> {rec_d['destination']}/{rec_d['decision_source']}")

    payload_s1 = {
        "submission_ids": [sid_a, sid_b, sid_c, sid_d],
        "lanes": {
            "pass": [sid_a, None],      # 放行道第 2 格漏读
            "reject": [sid_d],
            "manual": [sid_c],
        },
    }
    status, body = reconcile(api, payload_s1)
    rep.check("S1 POST /api/reconcile 返回 200", status == 200, f"status={status} body={str(body)[:300]}")
    rep.check("S1 check_status=ok", body.get("check_status") == "ok", body.get("check_status", ""))
    summary = body.get("summary") or {}
    rep.check("S1 合法对应唯一（solution_count=1）", summary.get("solution_count") == 1,
              f"solution_count={summary.get('solution_count')}")
    rep.check("S1 确认错道恰好 1 件", summary.get("confirmed_wrong_lane") == 1,
              f"summary={json.dumps(summary, ensure_ascii=False)}")
    wrong = body.get("wrong_lane_items", [])
    rep.check("S1 错道件正是 B（网关 reject，记录推断 pass）",
              len(wrong) == 1 and wrong[0]["submission_id"] == sid_b
              and wrong[0]["gateway_destination"] == "reject"
              and wrong[0]["possible_destinations"] == ["pass"],
              json.dumps(wrong, ensure_ascii=False)[:400])
    item_b = item_by_id(body, sid_b) if body.get("items") else {}
    rep.check("S1 B 的判定原因码为 all_possible_disagree",
              item_b.get("finding") == "all_possible_destinations_disagree_with_gateway_verdict",
              item_b.get("finding", ""))
    rep.check("S1 漏读格被推断为 B（blank_fills）",
              any(f.get("inferred_submission_id") == sid_b and f.get("lane") == "pass"
                  and f.get("position_1based") == 2 for f in body.get("blank_fills", [])),
              json.dumps(body.get("blank_fills"), ensure_ascii=False))
    rep.check("S1 还原的放行道顺序=[A,B]",
              body.get("reconstruction", {}).get("pass") == [sid_a, sid_b],
              json.dumps(body.get("reconstruction"), ensure_ascii=False))
    for sid, expect in [(sid_a, "pass"), (sid_c, "manual"), (sid_d, "reject")]:
        it = item_by_id(body, sid)
        rep.check(f"S1 其余件 {sid[-6:]} 无错道且唯一指向 {expect}",
                  it.get("wrong_lane") is False and it.get("possible_destinations") == [expect],
                  f"poss={it.get('possible_destinations')} wrong={it.get('wrong_lane')}")

    # 中文别名 + 空串 + 别名路径 /api/lane-check：结论必须一致。
    cn_payload = {
        "入线顺序": [sid_a, sid_b, sid_c, sid_d],
        "放行道": [sid_a, ""],
        "剔除道": [sid_d],
        "转人工道": [sid_c],
    }
    status2, body2 = reconcile_path(api, "/api/lane-check", cn_payload)
    rep.check("S1 别名路径 /api/lane-check + 中文字段 + 空串返回 200",
              status2 == 200, f"status={status2}")
    rep.check("S1 别名形态同样判定 B 错道 1 件",
              (body2.get("summary") or {}).get("confirmed_wrong_lane") == 1
              and [w["submission_id"] for w in body2.get("wrong_lane_items", [])] == [sid_b],
              json.dumps(body2.get("summary"), ensure_ascii=False))

    # ------------------------------------------------------------- S2 多解
    rep.section_start("S2. 通行记录多解：终判在可能集合内 -> 只标 ambiguous，不判错")
    api.put("/api/config",
            {"coarse_duration_ms": 5, "fine_duration_ms": 80,
             "coarse_confidence_threshold": 0.75, "early_start_default": False})

    sid_e = post_batch(api, CLEAR_PASS, 5000)
    sid_f = post_batch(api, AMBIGUOUS, 5000)   # 粗筛不达标 -> 精检 reject
    sid_g = post_batch(api, AMBIGUOUS, 5000)
    sid_h = post_batch(api, CLEAR_REJECT, 5000)
    for sid in (sid_e, sid_f, sid_g, sid_h):
        rec = wait_terminal(api, sid, timeout=10.0)
        rep.check(f"S2 批 {sid[-6:]} 已终判", rec["status"] in ("decided", "manual"),
                  f"{rec['destination']}/{rec['decision_source']}")
    rec_f = wait_terminal(api, sid_f)
    rec_g = wait_terminal(api, sid_g)
    rep.check("S2 两个模糊件精检终判均为 reject（与构造的核对答案一致）",
              rec_f["destination"] == "reject" and rec_g["destination"] == "reject",
              f"F={rec_f['destination']}/{rec_f['decision_source']} G={rec_g['destination']}/{rec_g['decision_source']}")

    payload_s2 = {
        "submission_ids": [sid_e, sid_f, sid_g, sid_h],
        "lanes": {
            "pass": [sid_e, ""],      # 1 个漏读
            "reject": ["", sid_h],    # 1 个漏读
            "manual": [],
        },
    }
    status, body = reconcile(api, payload_s2)
    rep.check("S2 POST /api/reconcile 返回 200", status == 200, f"status={status} body={str(body)[:300]}")
    summary = body.get("summary") or {}
    rep.check("S2 合法对应数=2（多解）", summary.get("solution_count") == 2,
              f"solution_count={summary.get('solution_count')}")
    rep.check("S2 不确认任何错道（终判均在可能集合内）",
              summary.get("confirmed_wrong_lane") == 0 and body.get("wrong_lane_items") == [],
              json.dumps(summary, ensure_ascii=False))
    rep.check("S2 标记 2 个多解件", summary.get("ambiguous") == 2,
              f"ambiguous={summary.get('ambiguous')}")
    it_e = item_by_id(body, sid_e)
    it_h = item_by_id(body, sid_h)
    it_f = item_by_id(body, sid_f)
    it_g = item_by_id(body, sid_g)
    rep.check("S2 E 唯一可能 pass", it_e.get("possible_destinations") == ["pass"],
              str(it_e.get("possible_destinations")))
    rep.check("S2 H 唯一可能 reject", it_h.get("possible_destinations") == ["reject"],
              str(it_h.get("possible_destinations")))
    rep.check("S2 F/G 可能去向均为 [pass, reject] 且 ambiguous=true",
              it_f.get("possible_destinations") == ["pass", "reject"] and it_f.get("ambiguous") is True
              and it_g.get("possible_destinations") == ["pass", "reject"] and it_g.get("ambiguous") is True,
              f"F={it_f.get('possible_destinations')} G={it_g.get('possible_destinations')}")

    # ------------------------------------------------------------- S3 冲突
    rep.section_start("S3. 无解 / 无法对应全批 -> 409 conflict 并给出冲突码")

    # S3a 格数不符：S1 批 4 件，记录只给 3 格。
    payload = {"submission_ids": [sid_a, sid_b, sid_c, sid_d],
               "lanes": {"pass": [sid_a], "reject": [sid_b], "manual": [sid_c]}}
    status, body = reconcile(api, payload)
    codes = {c.get("code") for c in body.get("conflicts", [])}
    rep.check("S3a 格数不符返回 409", status == 409, f"status={status}")
    rep.check("S3a check_status=conflict 且含 lane_cell_count_mismatch",
              body.get("check_status") == "conflict" and "lane_cell_count_mismatch" in codes,
              f"codes={codes}")

    # S3b 同道锚点逆序：pass=[C(入线第3), A(入线第1)]，顺序约束无解。
    payload = {"submission_ids": [sid_a, sid_b, sid_c],
               "lanes": {"pass": [sid_c, sid_a], "reject": [], "manual": [sid_b]}}
    status, body = reconcile(api, payload)
    codes = {c.get("code") for c in body.get("conflicts", [])}
    rep.check("S3b 锚点顺序矛盾返回 409", status == 409, f"status={status}")
    rep.check("S3b 含 no_valid_reconstruction",
              body.get("check_status") == "conflict" and "no_valid_reconstruction" in codes,
              f"codes={codes}")

    # S3c 批外单号 + 跨道重复。
    payload = {"submission_ids": [sid_a, sid_b],
               "lanes": {"pass": [sid_a, "INS-RECON-OUT-OF-BATCH"],
                         "reject": [sid_a, sid_b], "manual": []}}
    status, body = reconcile(api, payload)
    codes = {c.get("code") for c in body.get("conflicts", [])}
    rep.check("S3c 批外/重复记录返回 409", status == 409, f"status={status}")
    rep.check("S3c 同时报 lane_id_not_in_batch 与 duplicate_lane_read",
              "lane_id_not_in_batch" in codes and "duplicate_lane_read" in codes,
              f"codes={codes}")

    # ------------------------------------------------------------- 缺终判退回
    rep.section_start("S4. 送检号查不到终判 -> 整批退回并列出单号（409 rejected）")
    missing_ids = ["INS-RECON-MISSING-1", "INS-RECON-MISSING-2"]
    status, body = reconcile(api, {"submission_ids": missing_ids,
                                   "lanes": {"pass": [], "reject": [], "manual": []}})
    rep.check("S4 未知单号返回 409", status == 409, f"status={status}")
    rep.check("S4 check_status=rejected / reason=missing_final_verdicts",
              body.get("check_status") == "rejected"
              and body.get("reason") == "missing_final_verdicts",
              body.get("check_status", ""))
    listed = {m.get("submission_id"): m.get("reason") for m in body.get("missing_final_verdicts", [])}
    rep.check("S4 退回列表含两个未知单号且 reason=unknown",
              listed == {mid: "unknown" for mid in missing_ids}, json.dumps(listed, ensure_ascii=False))

    # 仍在处理中的单号也算“查不到终判”：把粗筛调慢后立即核对。
    api.put("/api/config", {"coarse_duration_ms": 4000, "fine_duration_ms": 80})
    sid_processing = post_batch(api, AMBIGUOUS, 60000)
    status, body = reconcile(api, {"submission_ids": [sid_processing, "INS-RECON-MISSING-X"],
                                   "lanes": {}})
    listed = {m.get("submission_id"): m.get("reason") for m in body.get("missing_final_verdicts", [])}
    rep.check("S4b 处理中单号 + 未知单号整批退回 409", status == 409 and body.get("check_status") == "rejected",
              f"status={status} body={str(body)[:200]}")
    rep.check("S4b 处理中单号原因 not_terminal、未知号原因 unknown",
              listed.get(sid_processing) == "not_terminal"
              and listed.get("INS-RECON-MISSING-X") == "unknown",
              json.dumps(listed, ensure_ascii=False))
    # 恢复常规配置（后台那条慢粗筛稍后会自行终判，不影响本脚本断言）。
    api.put("/api/config", {"coarse_duration_ms": 80, "fine_duration_ms": 600})

    # ------------------------------------------------------------- 422 结构
    rep.section_start("S5. 请求结构非法 -> 422")
    for name, bad in [
        ("空对象", {}),
        ("空入线列表", {"submission_ids": []}),
        ("51 个单号", {"submission_ids": [f"INS-BAD-{i:02d}" for i in range(51)]}),
        ("重复单号", {"submission_ids": ["INS-X", "INS-X"]}),
        ("道记录不是数组", {"submission_ids": ["INS-X"], "lanes": {"pass": "x"}}),
    ]:
        status, _ = reconcile(api, bad)
        rep.check(f"422 校验：{name}", status == 422, f"status={status}")

    # ------------------------------------------------------------- 汇总
    elapsed = time.monotonic() - t_wall0
    print(f"\n  核对实测脚本总耗时 {elapsed:.1f}s，目标服务：{args.base_url}")
    print("  说明：S1/S2/S3 的响应样例与完整断言见 --json-out 报告。")

    if args.json_out:
        out_path = os.path.abspath(args.json_out)
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump({"base_url": args.base_url, "elapsed_s": round(elapsed, 2),
                       "checks": rep.checks}, fh, ensure_ascii=False, indent=2)
        print(f"  断言结果已写入 {out_path}")

    return rep.summary()


def _safe_health(api: Api) -> Optional[dict[str, Any]]:
    try:
        return api.get("/health")
    except Exception:  # noqa: BLE001
        return None


if __name__ == "__main__":
    raise SystemExit(main())
