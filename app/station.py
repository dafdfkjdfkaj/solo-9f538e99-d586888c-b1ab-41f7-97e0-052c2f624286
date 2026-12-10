"""
签放台状态机：管理网格选择、抽排/检漏/签放规划动作、判定与持久化。

状态语义（与题面工作流一致）：
  初态 c=p=1, L=0，未检；可随时 reset（网格选择保留）。
  pump   ：抽排推进（S∈(0,20], τ∈(0,5]），提交 c,p。
  check  ：以“关阀(S=0,τ=1)末压”反演 L≥0：
             · 反演 L<0（无可行非负 L）→ 拒收，状态不变（HTTP 422）；
             · 0≤L≤0.012 → 合格，推进并提交关阀 τ=1 态，存 L；
             · L>0.012 → 禁封，返回判定但不提交、不覆盖原态（HTTP 200 accepted=false）。
  plan   ：仅合格后可用；填 pm>0，求 S=10 补 τ∈[0,5] 再关阀静置 3
           全程 p≤pm 的最小 τ；纯计算，不改态。
  grid   ：32/64 阶格切换，场双线性重采样，选择与全态写入 state.json（重启保留）。
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .engine import (Engine, make_engine, run_calibration,
                     GRIDS, DEFAULT_GRID, L_PASS, S_MAX, TAU_PUMP_MAX,
                     TAU_CHECK, TAU_REST, TOL_P, TOL_L, TOL_TAU)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STATE_PATH = PROJECT_ROOT / "data" / "state.json"


class StationError(Exception):
    def __init__(self, code: str, message: str, status: int = 400,
                 payload: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.payload = payload or {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _finite_float(v: Any, name: str) -> float:
    if isinstance(v, bool):
        raise StationError("bad_parameter", f"参数 {name} 必须是数值")
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise StationError("bad_parameter", f"参数 {name} 必须是数值，收到 {v!r}")
    if not math.isfinite(f):
        raise StationError("bad_parameter", f"参数 {name} 必须是有限数")
    return f


class Station:
    def __init__(self, state_path: Optional[Path | str] = None,
                 grid: int = DEFAULT_GRID, backend: str = "auto"):
        self.state_path = Path(state_path) if state_path else Path(
            os.environ.get("STATION_STATE", DEFAULT_STATE_PATH))
        self.lock = threading.RLock()
        self.started_at = time.time()
        self.backend_name = "pure-stdlib"
        self.grid = grid
        self.L = 0.0
        self.checked = False
        self.qualified = False
        self.last_check: Optional[dict] = None
        self.history: list[dict] = []
        self.engine: Engine = make_engine(grid, backend)
        self._detect_backend()
        self._load()

    def _detect_backend(self):
        cls = type(self.engine).__name__
        self.backend_name = "numpy-vectorized" if cls == "NumpyEngine" else "pure-stdlib"

    # ---------------- 持久化 ----------------

    def _load(self):
        if not self.state_path.exists():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception as exc:  # 损坏文件不阻塞启动
            try:
                bak = self.state_path.with_suffix(".json.broken")
                self.state_path.rename(bak)
            except OSError:
                pass
            self.history.append({"time": _now(), "action": "state_recover",
                                 "detail": f"state file unreadable: {exc}"})
            return
        grid = int(data.get("grid", DEFAULT_GRID))
        if grid not in GRIDS:
            grid = DEFAULT_GRID
        # 以文件网格重建引擎（保持当前可用后端）
        backend = "numpy" if self.backend_name == "numpy-vectorized" else "auto"
        self.grid = grid
        self.engine = make_engine(grid, backend)
        self._detect_backend()
        sim = data.get("sim") or {}
        c = sim.get("c")
        if isinstance(c, list) and len(c) == grid * grid:
            self.engine.c = [float(x) for x in c]
            self.engine.p = float(sim.get("p", 1.0))
        self.L = float(data.get("L", 0.0))
        self.engine.L = self.L
        self.checked = bool(data.get("checked", False))
        self.qualified = bool(data.get("qualified", False))
        self.last_check = data.get("last_check")
        self.history = list(data.get("history", []))[-200:]

    def save(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "version": 1,
            "saved_at": _now(),
            "grid": self.grid,
            "backend": self.backend_name,
            "L": self.L,
            "checked": self.checked,
            "qualified": self.qualified,
            "last_check": self.last_check,
            "history": self.history[-200:],
            "sim": {"c": self.engine.c, "p": self.engine.p},
        }
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def _log(self, action: str, **detail):
        rec = {"time": _now(), "action": action, **detail}
        self.history.append(rec)
        if len(self.history) > 200:
            self.history = self.history[-200:]
        return rec

    # ---------------- 状态视图 ----------------

    def public_state(self, include_field: bool = False) -> dict:
        with self.lock:
            verdict = "unchecked"
            if self.checked:
                verdict = "qualified" if self.qualified else "seal_forbidden"
            out = {
                "ok": True,
                "service": "tube-signoff-station",
                "grid": self.grid,
                "grids": list(GRIDS),
                "backend": self.backend_name,
                "p": self.engine.p,
                "L": self.L,
                "L_threshold": L_PASS,
                "checked": self.checked,
                "qualified": self.qualified,
                "verdict": verdict,
                "last_check": self.last_check,
                "balance_error_last": (self.last_check or {}).get("balance_error"),
                "history": self.history[-30:][::-1],
                "config": {
                    "D_core": 0.02, "D_wall": 1.0,
                    "core": [0.25, 0.25, 0.75, 0.75],
                    "robin_R": 2.0, "p_cap": 0.1,
                    "check_tau": TAU_CHECK, "rest_tau": TAU_REST,
                    "S_pump_default": 10.0,
                    "tolerances": {"p": TOL_P, "L": TOL_L, "tau": TOL_TAU},
                },
                "uptime_s": round(time.time() - self.started_at, 1),
                "server_time": _now(),
            }
            if include_field:
                out["field"] = {"n": self.grid, "c": self.engine.c}
            return out

    def field(self) -> dict:
        with self.lock:
            return {"n": self.grid, "c": list(self.engine.c),
                    "core": [0.25, 0.75]}

    # ---------------- 动作 ----------------

    def reset(self) -> dict:
        with self.lock:
            self.engine = make_engine(self.grid)
            self._detect_backend()
            self.L = 0.0
            self.engine.L = 0.0
            self.checked = False
            self.qualified = False
            self.last_check = None
            self._log("reset", grid=self.grid, note="初态 c=p=1, L=0 未检")
            self.save()
            return self.public_state()

    def set_grid(self, grid: Any) -> dict:
        g = _finite_float(grid, "grid")
        if g != int(g) or int(g) not in GRIDS:
            raise StationError("bad_parameter",
                               f"网格阶数只能是 {list(GRIDS)}，收到 {grid!r}")
        g = int(g)
        with self.lock:
            if g != self.grid:
                old = self.engine
                new = make_engine(g)
                new.resample_from(old.c, old.n)
                new.p = old.p
                new.L = self.L
                self.engine = new
                self.grid = g
                self._detect_backend()
                self._log("set_grid", **{"from": old.n, "to": g,
                                         "resampled": True})
                self.save()
            return self.public_state()

    def pump(self, S: Any, tau: Any, dt: float = 0.01) -> dict:
        S = _finite_float(S, "S")
        tau = _finite_float(tau, "tau")
        if not (0.0 < S <= S_MAX):
            raise StationError("bad_parameter",
                               f"抽排速率 S 必须在 (0, {S_MAX}]，收到 {S}")
        if not (0.0 < tau <= TAU_PUMP_MAX):
            raise StationError("bad_parameter",
                               f"推进时长 τ 必须在 (0, {TAU_PUMP_MAX}]，收到 {tau}")
        with self.lock:
            t0 = time.perf_counter()
            c, p, info = self.engine.run_phase(
                S=S, tau=tau, L=0.0, dt=dt, record=True)
            wall = time.perf_counter() - t0
            rec = self._log("pump", S=S, tau=tau, p_end=p,
                            balance_error=info.balance_error,
                            steps=info.steps, wall_s=round(wall, 3))
            self.save()
            return {
                "ok": True, "accepted": True, "action": "pump",
                "S": S, "tau": tau, "p_end": p,
                "balance_error": info.balance_error,
                "steps": info.steps, "wall_s": round(wall, 3),
                "curve": info.curve,
                "state": self.public_state(),
                "record": rec,
            }

    def check(self, p_end: Any, dt: float = 0.01) -> dict:
        """检漏反演。返回结果字典；拒收/禁封通过状态字段或异常表达。"""
        p_obs = _finite_float(p_end, "p_end")
        if p_obs < 0:
            raise StationError("bad_parameter",
                               f"关阀末压 p_end 不能为负，收到 {p_obs}")
        with self.lock:
            state = self.engine.clone_state()
            t0 = time.perf_counter()
            inv = self.engine.invert_leak(p_obs, state, tau=TAU_CHECK, dt=dt)
            wall = time.perf_counter() - t0
            diag = {
                "p_obs": p_obs,
                "p_floor_L0": inv["p_floor"],
                "kappa": inv["kappa"],
                "L_raw": inv["L_raw"],
                "wall_s": round(wall, 3),
            }
            # 1) 无可行 L≥0 → 拒收保原态
            if not inv["feasible"]:
                self._log("check_rejected_no_solution", **diag)
                self.save()
                raise StationError(
                    "no_feasible_leak",
                    f"末压 {p_obs:g} 低于关阀残氢反弹下限 "
                    f"p(L=0)={inv['p_floor']:.4f}，反演得 L={inv['L_raw']:.5f}<0，"
                    "L≥0 约束下无解，拒收并保持原态",
                    status=422, payload={"result": {**diag, "feasible": False,
                                                  "verdict": "rejected"}})
            L = inv["L"]
            # 2) 禁封：L 超阈值 → 出判定但不提交
            if L > L_PASS + 1e-9:
                rec = self._log("check_seal_forbidden", p_obs=p_obs, L=L, **{})
                self.save()
                return {
                    "ok": True, "accepted": False, "action": "check",
                    "verdict": "seal_forbidden",
                    "p_obs": p_obs, "L": L, "L_threshold": L_PASS,
                    "seal_allowed": False, "state_committed": False,
                    "diagnostics": diag, "wall_s": round(wall, 3),
                    "state": self.public_state(), "record": rec,
                    "message": f"反演 L={L:.5f} > {L_PASS}，判定禁封，拒收且原态保留",
                }
            # 3) 合格：实际推进关阀 τ=1 并提交，存 L
            inv2, c_new, p_new, L_used = self.engine.check_commit(
                p_obs, state, tau=TAU_CHECK, dt=dt)
            self.engine.c = c_new
            self.engine.p = p_new
            self.engine.L = L_used
            self.L = L_used
            self.checked = True
            self.qualified = True
            self.last_check = {
                "time": _now(), "p_obs": p_obs, "L": L_used,
                "p_end": p_new, "qualified": True,
                "balance_error": inv2.get("balance_error"),
                "curve": inv2.get("curve"),
            }
            rec = self._log("check_qualified", p_obs=p_obs, L=L_used,
                            p_end=p_new,
                            balance_error=inv2.get("balance_error"))
            self.save()
            return {
                "ok": True, "accepted": True, "action": "check",
                "verdict": "qualified",
                "p_obs": p_obs, "L": L_used, "L_threshold": L_PASS,
                "seal_allowed": True, "state_committed": True,
                "p_end": p_new,
                "balance_error": inv2.get("balance_error"),
                "curve": inv2.get("curve"),
                "diagnostics": diag, "wall_s": round(wall, 3),
                "state": self.public_state(), "record": rec,
                "message": f"反演 L={L_used:.5f} ≤ {L_PASS}，合格，准予签放",
            }

    def plan(self, pm: Any, dt: float = 0.05) -> dict:
        """pm 签放规划：求最小补抽 τ；不改态。"""
        pmf = _finite_float(pm, "pm")
        if pmf <= 0:
            raise StationError("bad_parameter", f"签放压力阈值 pm 必须 > 0，收到 {pm}")
        with self.lock:
            if not (self.checked and self.qualified and self.L <= L_PASS + 1e-9):
                raise StationError(
                    "not_qualified",
                    "仅在检漏反演合格（L≤0.012）后才能进行 pm 补抽规划；"
                    "当前状态未合格，请先完成抽排与检漏",
                    status=409)
            state = self.engine.clone_state()
            t0 = time.perf_counter()
            plan = self.engine.plan_min_tau(
                pmf, state, L=self.L, S=10.0, tau_max=TAU_PUMP_MAX,
                rest=TAU_REST, dt=dt)
            wall = time.perf_counter() - t0
            if not plan.get("feasible"):
                self._log("plan_no_solution", pm=pmf, L=self.L)
                self.save()
                raise StationError(
                    "no_solution",
                    f"在 S=10、补抽 τ∈[0,{TAU_PUMP_MAX}] 后关阀静置 {TAU_REST} 全程 "
                    f"p≤pm={pmf:g} 无解（τ={TAU_PUMP_MAX} 时最大 p="
                    f"{plan.get('p_at_taumax_max'):.4f}），拒收并保持原态",
                    status=422, payload={"plan": {k: v for k, v in plan.items()
                                                  if k != "curve"}})
            tau_min = plan["tau_min"]
            rec = self._log("plan", pm=pmf, tau_min=tau_min,
                            max_p=plan["max_p"], max_p_time=plan["max_p_time"],
                            evaluations=plan["evaluations"], wall_s=round(wall, 3),
                            note="规划查询，未改态")
            self.save()
            return {
                "ok": True, "accepted": True, "action": "plan",
                "pm": pmf, "S": 10.0, "L": self.L,
                "rest_tau": TAU_REST, "tau_min": tau_min,
                "tau_range": [0.0, TAU_PUMP_MAX],
                "max_p": plan["max_p"], "max_p_time": plan["max_p_time"],
                "bracket": plan.get("bracket"),
                "evaluations": plan["evaluations"],
                "curve": plan["curve"],
                "wall_s": round(wall, 3),
                "state_changed": False,
                "state": self.public_state(), "record": rec,
                "message": f"pm={pmf:g}：最小补抽 τ≈{tau_min:.3f}（S=10），"
                           f"关阀静置 {TAU_REST} 全程最大 p={plan['max_p']:.4f}≤pm",
            }

    def calibration(self) -> dict:
        """内置标定序列自检（一次性沙箱引擎，不动站台态）。"""
        with self.lock:
            t0 = time.perf_counter()
            eng = make_engine(self.grid)
            res = run_calibration(self.grid, engine=eng)
            res["wall_s"] = round(time.perf_counter() - t0, 3)
            res["backend"] = type(eng).__name__
            return res
