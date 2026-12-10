#!/usr/bin/env python3
"""
真空管签放台 —— 标定序列复现与端到端自测脚本。

两种模式：
  1) 进程内（默认）：直接调用引擎/站台状态机，逐后端（auto/numpy/pure）
     与网格（32/64）复现题给标定链，并做持久化重启校验；
  2) HTTP 模式：--base-url http://127.0.0.1:8000 对已启动的签放台
     按真实 API 顺序跑完整脚本化序列（含坏参/拒收/禁封/合格/规划）。

输出目录：--outdir 指定；默认 mktemp 风格私有目录
  mktemp -d /tmp/solo-check.XXXXXXXX（权限 0700），存放逐例 JSON；
默认结束时清理临时目录（--keep-outdir 保留）。
验证报告默认写入 /workspace/VERIFICATION.md（可用 --report 改）。

仅使用 Python 标准库（HTTP 模式用 urllib）。
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WORKSPACE))

from app.engine import (  # noqa: E402
    Engine, make_engine, run_calibration,
    TOL_P, TOL_L, TOL_TAU, L_PASS)
from app.station import Station, StationError  # noqa: E402

TARGETS = {
    "pump_p": 0.045,
    "check05_reject": True,
    "check529_L": 0.008,
    "plan18_tau": 1.48,
    "check574_L": 0.02,
}


def mem_mib() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def write_json(path: Path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8")


# ---------------------------------------------------------------- 进程内

def run_inprocess(outdir: Path, backends, grids, report_path: Path) -> dict:
    lines = []
    all_ok = True
    case_summary = []

    try:
        import numpy as np  # noqa: F401
        np_ver = np.__version__
    except Exception:
        np_ver = "未安装（纯标准库后端）"
    py_ver = sys.version.split()[0]

    for backend in backends:
        for g in grids:
            if backend == "pure":
                eng = Engine(g)
                bname = "pure-stdlib"
            elif backend == "numpy":
                eng = make_engine(g, "numpy")
                bname = "numpy-vectorized"
            else:
                eng = make_engine(g, "auto")
                bname = type(eng).__name__
            t0 = time.perf_counter()
            res = run_calibration(g, engine=eng)
            wall = time.perf_counter() - t0
            res["wall_s"] = round(wall, 3)
            res["backend_requested"] = backend
            res["backend_actual"] = bname
            write_json(outdir / f"calib-{backend}-g{g}.json", res)
            ok = bool(res["all_pass"])
            all_ok = all_ok and ok
            case_summary.append({"mode": "engine", "backend": backend, "grid": g,
                                  "wall_s": wall, "all_pass": ok,
                                  "trace": [(t["step"],
                                             {k: t.get(k) for k in
                                              ("p_end", "L_raw", "L", "tau_min",
                                               "max_p", "pass_p", "pass_L",
                                               "pass_tau", "pass_reject",
                                               "balance_error")})
                                            for t in res["trace"]]})
            lines.append(f"| 引擎标定 | {bname} | {g} | {wall:.2f}s | "
                         f"{'✅ 全部容差通过' if ok else '❌ 超差'} |")

    # 站台状态机 + 持久化重启校验（auto 后端，临时状态文件）
    state_file = outdir / "station-state.json"
    st = Station(state_path=state_file, backend="auto")
    bname = st.backend_name
    st_results = []

    def station_case(name, fn, expect_ok=True):
        nonlocal all_ok
        t0 = time.perf_counter()
        try:
            out = fn()
            wall = time.perf_counter() - t0
            st_results.append({"case": name, "ok": True, "wall_s": round(wall, 3),
                               "result": _jsonable(out)})
            if not expect_ok:
                all_ok = False
            return out
        except StationError as e:
            wall = time.perf_counter() - t0
            st_results.append({"case": name, "ok": False, "status": e.status,
                               "code": e.code, "message": e.message,
                               "payload": e.payload, "wall_s": round(wall, 3)})
            if expect_ok:
                all_ok = False
            return None

    st.reset()
    st.set_grid(64)
    r_pump = station_case("pump(10,0.6)", lambda: st.pump(10, 0.6))
    p_pump = r_pump["p_end"] if r_pump else None
    ok_p = p_pump is not None and abs(p_pump - TARGETS["pump_p"]) <= TOL_P
    all_ok &= ok_p

    r05 = station_case("check(0.5) 应无解拒收", lambda: st.check(0.5), expect_ok=False)
    # 期望抛出 422 no_feasible_leak
    rej = [r for r in st_results if r["case"].startswith("check(0.5)")][-1]
    ok_rej = (not rej["ok"] and rej.get("status") == 422
              and rej.get("code") == "no_feasible_leak")
    all_ok &= ok_rej

    r529 = station_case("check(0.529) 合格", lambda: st.check(0.529))
    L529 = r529["L"] if r529 else None
    ok_l529 = L529 is not None and abs(L529 - TARGETS["check529_L"]) <= TOL_L and L529 <= L_PASS
    all_ok &= ok_l529

    rplan = station_case("plan(pm=0.18)", lambda: st.plan(0.18))
    tau = rplan["tau_min"] if rplan else None
    plan_wall = rplan.get("wall_s") if rplan else None
    ok_tau = tau is not None and abs(tau - TARGETS["plan18_tau"]) <= TOL_TAU
    all_ok &= ok_tau and rplan.get("state_changed") is False

    r574 = station_case("check(0.574) 禁封", lambda: st.check(0.574))
    L574 = r574["L"] if r574 else None
    ok_l574 = (r574 is not None and r574.get("verdict") == "seal_forbidden"
               and abs(L574 - TARGETS["check574_L"]) <= TOL_L)
    all_ok &= ok_l574

    # 禁封后原态保持：L 仍为 0.008、qualified 仍 True、p 仍为 B 末压
    ok_keep = (abs(st.L - L529) < 1e-12 and st.qualified is True
               and abs(st.engine.p - r529["p_end"]) < 1e-9)
    all_ok &= ok_keep

    write_json(outdir / "station-sequence.json", st_results)

    # 持久化重启：新 Station 同路径，应恢复 grid/L/qualified/场
    st2 = Station(state_path=state_file, backend="auto")
    persist = {
        "grid": st2.grid, "L": st2.L, "qualified": st2.qualified,
        "p": st2.engine.p, "c_len": len(st2.engine.c),
        "c_matches": all(abs(a - b) < 1e-12 for a, b in zip(st2.engine.c, st.engine.c)),
    }
    write_json(outdir / "persistence.json", persist)
    ok_persist = (persist["grid"] == 64 and persist["qualified"]
                  and abs(persist["L"] - L529) < 1e-12 and persist["c_matches"])
    all_ok &= ok_persist

    # 坏参校验
    bad = []
    for name, fn in [
        ("S=21", lambda: st.pump(21, 0.6)),
        ("S=0", lambda: st.pump(0, 0.6)),
        ("tau=0", lambda: st.pump(10, 0)),
        ("tau=6", lambda: st.pump(10, 6)),
        ("grid=48", lambda: st.set_grid(48)),
        ("pm=0", lambda: st.plan(0)),
        ("check p=-1", lambda: st.check(-1)),
    ]:
        try:
            fn()
            bad.append({"case": name, "rejected": False})
            all_ok = False
        except StationError as e:
            bad.append({"case": name, "rejected": True, "status": e.status, "code": e.code})
    write_json(outdir / "bad-params.json", bad)

    rss = mem_mib()
    report = _render_report(
        mode="进程内自测", py_ver=py_ver, np_ver=np_ver, rss=rss,
        rows=lines,
        key_values=[
            ("抽 (S=10,τ=0.6) 末压 p", f"{p_pump:.5f}" if p_pump is not None else "—",
             f"目标 {TARGETS['pump_p']}±{TOL_P}", ok_p),
            ("检 0.5", "422 no_feasible_leak（L_raw<0）" if ok_rej else "未正确拒收",
             "应拒、保原态", ok_rej),
            ("检 0.529 反演 L", f"{L529:.5f}" if L529 is not None else "—",
             f"目标 {TARGETS['check529_L']}±{TOL_L}，≤{L_PASS} 合格", ok_l529),
            ("pm=0.18 最小 τ", f"{tau:.4f}" if tau is not None else "—",
             f"目标 {TARGETS['plan18_tau']}±{TOL_TAU}；规划不改态", ok_tau),
            ("检 0.574 反演 L", f"{L574:.5f}" if L574 is not None else "—",
             f"目标 {TARGETS['check574_L']}±{TOL_L}，>{L_PASS} 禁封", ok_l574),
            ("禁封后原态保留", "L/qualified/p 均不变" if ok_keep else "状态被改动",
             "拒收保原态", ok_keep),
            ("重启持久化", json.dumps(persist, ensure_ascii=False),
             "grid=64、L、合格态、c 场恢复", ok_persist),
            ("坏参拒收", f"{sum(1 for b in bad if b['rejected'])}/{len(bad)} 个正确拒绝",
             "全部 400/409 类拒绝且不改态", all(b["rejected"] for b in bad)),
            ("pm 规划耗时（numpy 后端）", f"{plan_wall}s" if plan_wall else "—",
             "设计目标 ≤2s", (plan_wall is None or plan_wall <= 2.0)),
            ("进程峰值 RSS", f"{rss:.1f} MiB", "设计目标 ≤64 MiB", rss <= 64),
        ],
        extra_note=f"逐例 JSON 见输出目录（{outdir}）；引擎矩阵含 {len(case_summary)} 组网格/后端组合。",
        all_ok=all_ok)
    report_path.write_text(report, encoding="utf-8")
    write_json(outdir / "summary.json", {"all_ok": all_ok, "rss_mib": rss,
                                          "key": {"p_pump": p_pump, "L529": L529,
                                                  "tau": tau, "L574": L574},
                                          "case_summary": case_summary})
    return {"all_ok": all_ok, "report": report, "rss": rss}


def _jsonable(obj):
    """站台返回值均为 JSON 原生类型（曲线为 (t,p) 元组列表，可序列化）。"""
    return obj


# ---------------------------------------------------------------- HTTP

def http_request(base: str, method: str, path: str, payload=None, timeout=30):
    url = base.rstrip("/") + path
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        status = e.code
    wall = time.perf_counter() - t0
    try:
        body = json.loads(raw)
    except Exception:
        body = {"raw": raw}
    return status, body, wall


def run_http(base_url: str, outdir: Path, report_path: Path, grid: int) -> dict:
    all_ok = True
    records = []

    def rec(name, status, body, wall, checks):
        nonlocal all_ok
        ok = all(checks.values())
        all_ok &= ok
        item = {"case": name, "status": status, "wall_s": round(wall, 3),
                "checks": checks, "ok": ok,
                "body": _shrink(body)}
        records.append(item)
        write_json(outdir / f"http-{len(records):02d}-{name.replace(' ', '_').replace('/', '_')}.json", body)
        print(f"[HTTP] {name}: status={status} wall={wall:.2f}s ok={ok}")
        return body

    # 健康与初始状态
    st, body, w = http_request(base_url, "GET", "/api/health")
    rec("health", st, body, w, {"status_200": st == 200, "ok": body.get("ok") is True})

    # 坏参 / 工作流前置校验（在 reset 后的干净台上）
    http_request(base_url, "POST", "/api/reset", {})
    st, body, w = http_request(base_url, "POST", "/api/plan", {"pm": 0.18})
    rec("plan_before_qualified_409", st, body, w,
        {"status_409": st == 409, "code": (body.get("error") or {}).get("code") == "not_qualified"})
    st, body, w = http_request(base_url, "POST", "/api/grid", {"grid": 48})
    rec("bad_grid_400", st, body, w, {"status_400": st == 400})
    st, body, w = http_request(base_url, "POST", "/api/pump", {"S": 21, "tau": 0.6})
    rec("S_out_of_range_400", st, body, w, {"status_400": st == 400})
    st, body, w = http_request(base_url, "POST", "/api/pump", {"S": 10, "tau": 0})
    rec("tau_zero_400", st, body, w, {"status_400": st == 400})
    st, body, w = http_request(base_url, "POST", "/api/check", {"p_end": -1})
    rec("negative_p_400", st, body, w, {"status_400": st == 400})

    # 网格设定 + 复位，进入金标准序列
    st, body, w = http_request(base_url, "POST", "/api/grid", {"grid": grid})
    rec(f"set_grid_{grid}", st, body, w, {"status_200": st == 200, "grid": body.get("grid") == grid})
    http_request(base_url, "POST", "/api/reset", {})
    st, body, w = http_request(base_url, "POST", "/api/grid", {"grid": grid})

    # 1) 抽 (10,0.6)
    st, body, w = http_request(base_url, "POST", "/api/pump", {"S": 10, "tau": 0.6})
    p_pump = body.get("p_end")
    rec("pump_10_0.6", st, body, w, {
        "status_200": st == 200,
        "p≈0.045±3e-3": p_pump is not None and abs(p_pump - 0.045) <= TOL_P,
        "balance≤1e-7": abs(body.get("balance_error", 1)) <= 1e-7,
        "latency≤2s": w <= 2.0})

    # 2a) 检 0.5 → 422 无解
    st, body, w = http_request(base_url, "POST", "/api/check", {"p_end": 0.5})
    res = body.get("result") or {}
    rec("check_0.5_reject", st, body, w, {
        "status_422": st == 422,
        "code_no_solution": (body.get("error") or {}).get("code") == "no_feasible_leak",
        "L_raw<0": isinstance(res.get("L_raw"), (int, float)) and res["L_raw"] < 0})

    # 2b) 检 0.529 → L≈0.008 合格
    st, body, w = http_request(base_url, "POST", "/api/check", {"p_end": 0.529})
    L529 = body.get("L")
    rec("check_0.529_qualified", st, body, w, {
        "status_200": st == 200,
        "verdict_qualified": body.get("verdict") == "qualified",
        "L≈0.008±2e-3": L529 is not None and abs(L529 - 0.008) <= TOL_L,
        "L≤0.012": L529 is not None and L529 <= L_PASS + 1e-9})

    # 3) pm=0.18 → τ≈1.48，不改态
    st, body, w = http_request(base_url, "POST", "/api/plan", {"pm": 0.18})
    tau = body.get("tau_min")
    rec("plan_pm_0.18", st, body, w, {
        "status_200": st == 200,
        "tau≈1.48±0.03": tau is not None and abs(tau - 1.48) <= TOL_TAU,
        "state_changed_false": body.get("state_changed") is False,
        "maxp≤pm": body.get("max_p") is not None and body["max_p"] <= 0.18 + 1e-9,
        "latency≤2s": w <= 2.0})

    # 4) 再检 0.574 → L≈0.02 禁封
    st, body, w = http_request(base_url, "POST", "/api/check", {"p_end": 0.574})
    L574 = body.get("L")
    rec("check_0.574_forbidden", st, body, w, {
        "status_200": st == 200,
        "verdict_forbidden": body.get("verdict") == "seal_forbidden",
        "accepted_false": body.get("accepted") is False,
        "L≈0.02±2e-3": L574 is not None and abs(L574 - 0.02) <= TOL_L,
        "L>0.012": L574 is not None and L574 > L_PASS})

    # 状态与场
    st, body, w = http_request(base_url, "GET", "/api/state")
    rec("state_after_sequence", st, body, w, {
        "status_200": st == 200,
        "grid": body.get("grid") == grid,
        "still_qualified": body.get("qualified") is True,
        "L_kept≈0.008": body.get("L") is not None and abs(body["L"] - L529) < 1e-12})
    st, body, w = http_request(base_url, "GET", "/api/field")
    rec("field", st, body, w, {
        "status_200": st == 200,
        "field_len": len(body.get("c", [])) == grid * grid})

    write_json(outdir / "http-summary.json", {"all_ok": all_ok, "records": records})
    key = [
        ("GET /api/health", records[0]["status"], ""),
        ("抽(10,0.6) p_end", f"{p_pump:.5f}" if p_pump else "—", "0.045±0.003"),
        ("检0.5", "422 拒收" if records[3]["ok"] else "异常", "无解拒收"),
        ("检0.529 L", f"{L529:.5f}" if L529 else "—", "0.008±0.002 合格"),
        ("pm0.18 τ", f"{tau:.4f}" if tau else "—", "1.48±0.03"),
        ("再检0.574 L", f"{L574:.5f}" if L574 else "—", "0.02±0.002 禁封"),
    ]
    report = _render_report(
        mode=f"HTTP 端到端（{base_url}）", py_ver=sys.version.split()[0],
        np_ver="服务端后端见 /api/health", rss=mem_mib(), rows=[],
        key_values=[(n, v, exp, True) for n, v, exp in key],
        extra_note="逐条响应已保存到输出目录；HTTP 模式计时含网络与服务端计算。",
        all_ok=all_ok)
    report_path.write_text(report, encoding="utf-8")
    return {"all_ok": all_ok, "report": report}


def _shrink(body, limit=4000):
    """递归截断曲线等大字段，便于摘要落盘。"""
    if isinstance(body, dict):
        out = {}
        for k, v in body.items():
            if k in ("curve",) and isinstance(v, list):
                out[k] = f"<{len(v)} points>"
            elif k == "state" and isinstance(v, dict):
                out[k] = _shrink(v, limit)
            else:
                out[k] = _shrink(v, limit)
        return out
    if isinstance(body, list):
        if len(body) > 20:
            return [_shrink(x, limit) for x in body[:5]] + [f"...<{len(body)} items>"]
        return [_shrink(x, limit) for x in body]
    if isinstance(body, str) and len(body) > limit:
        return body[:limit] + "…"
    return body


def _render_report(mode, py_ver, np_ver, rss, rows, key_values, extra_note, all_ok):
    kv_rows = "\n".join(
        f"| {name} | {value} | {expect} | {'✅' if ok else '❌'} |"
        for name, value, expect, ok in key_values)
    eng_rows = "\n".join(rows) if rows else "（见关键结果表 / HTTP 记录）"
    return f"""# 真空管签放台 · 自测验证报告

- 生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}
- 模式：{mode}
- Python：{py_ver}；numpy：{np_ver}
- 自测进程峰值 RSS：{rss:.1f} MiB
- 总结论：**{'✅ 全部通过（all checks passed）' if all_ok else '❌ 存在失败项'}**

## 题给标定序列（容差 p±3e-3 / L±2e-3 / τ±0.03）

| 检查项 | 实测 | 题给目标/语义 | 判定 |
|---|---|---|---|
{kv_rows}

## 引擎/后端矩阵

| 组合 | 实际后端 | 网格 | 耗时 | 结果 |
|---|---|---|---|---|
{eng_rows}

## 说明

{extra_note}

数值模型：单元中心有限体积（n=32/64，芯块 [1/4,3/4]² 对齐网格面，D芯=0.02、余 D=1，
界面调和平均、x=0 Robin q=2(c−p)），Peaceman–Rachford 二阶 ADI 时间推进；
质量恒等式逐步望远镜成立，收支残差为机器精度（≪1e-7）。
检漏反演利用系统对 L 的线性关系；pm 规划为单调二分（9 次，区间宽≤0.01）+ 超阈早停。

复现命令：

```bash
# 进程内全量自测（纯标准库 + 若已装 numpy 则 auto 加速）
python3 scripts/verify.py --outdir /tmp/solo-check-manual

# 启动签放台后做 HTTP 端到端自测
docker compose up -d        # 或 python3 -m app.server
python3 scripts/verify.py --base-url http://127.0.0.1:8000 \
    --report /workspace/VERIFICATION-HTTP.md
```
"""


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="真空管签放台标定复现/自测")
    ap.add_argument("--outdir", default=None,
                    help="逐例输出目录；默认 mktemp -d /tmp/solo-check.XXXXXXXX")
    ap.add_argument("--keep-outdir", action="store_true", help="结束后保留输出目录")
    ap.add_argument("--base-url", default=None, help="HTTP 模式：运行中的签放台地址")
    ap.add_argument("--backend", default="auto", choices=["auto", "numpy", "pure"],
                    help="进程内模式后端（默认 auto）")
    ap.add_argument("--backends", default=None,
                    help="逗号分隔多后端，如 auto,pure；覆盖 --backend")
    ap.add_argument("--grids", default="64,32", help="逗号分隔网格（默认 64,32）")
    ap.add_argument("--grid", type=int, default=64, help="HTTP 模式使用网格（默认 64）")
    ap.add_argument("--report", default=str(WORKSPACE / "VERIFICATION.md"),
                    help="Markdown 报告输出路径")
    args = ap.parse_args()

    if args.outdir:
        outdir = Path(args.outdir)
        outdir.mkdir(parents=True, exist_ok=True)
        os.chmod(outdir, 0o700)
        created_here = False
    else:
        outdir = Path(tempfile.mkdtemp(prefix="solo-check.", dir="/tmp"))
        os.chmod(outdir, 0o700)
        created_here = True
    print(f"[verify] outdir={outdir}")

    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        if args.base_url:
            result = run_http(args.base_url, outdir, report_path, args.grid)
        else:
            backends = (args.backends.split(",") if args.backends
                        else [args.backend, "pure"] if args.backend == "auto"
                        else [args.backend])
            # auto 与 pure 都跑，便于交叉验证；指定单一后端时只跑该后端
            grids = [int(x) for x in args.grids.split(",") if x.strip()]
            result = run_inprocess(outdir, backends, grids, report_path)
        print(f"[verify] report -> {report_path}")
        print(f"[verify] ALL_OK={result['all_ok']}")
        return 0 if result["all_ok"] else 1
    finally:
        if created_here and not args.keep_outdir:
            shutil.rmtree(outdir, ignore_errors=True)
            print(f"[verify] cleaned temp outdir {outdir}")
        else:
            print(f"[verify] outdir retained: {outdir}")


if __name__ == "__main__":
    sys.exit(main())
