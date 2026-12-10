"""
真空管脱氢检漏 · 网页签放台 —— 核心数值引擎（仅 Python 标准库）。

物理模型（题面）：
  计算域 壁 [0,1]^2；芯 [1/4,3/4]^2。
  扩散系数：芯 D=0.02（慢扩散储氢区），其余（壁/外层）D=1。
  c_t = ∇·(D∇c)，芯/壁界面 -D∇c 法向通量连续（有限体积面调和平均）。
  x=0 壁面出壁通量 q = R(c_b - p)，R=2（Robin）；其余三壁零通量。
  0.1 p_t = ∫_0^1 q dy - S p + L。
  初态 c=p=1, L=0。

离散：n×n 单元中心有限体积（n=32/64，芯块恰好对齐单元面）。
时间：向后 Euler 的交替方向（x、y 各一次隐式 Thomas 扫掠），无条件稳定；
p 的抽除项隐式处理，泄漏/交换项与 c 扫掠使用同一组离散通量，
因此离散质量恒等式   Δ( h²Σc + 0.1p ) = Σ dt·(L - S·p_new)   逐步行望远镜成立，
收支残差为机器精度量级（题面要求 ≤ 1e-7）。

检漏反演利用系统对 L 的线性：p_end(L) = p_end(0) + L·κ，
故 L = (p_obs - p_end(0)) / κ；L<0 即 L≥0 约束下无解。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable, Optional

# ---------------------------------------------------------------- 常量

GRIDS = (32, 64)
DEFAULT_GRID = 64          # 按细格判定
D_CORE = 0.02
D_WALL = 1.0
CORE_LO = 0.25
CORE_HI = 0.75
ROBIN_R = 2.0              # q = 2(c - p)
P_CAP = 0.1                # 0.1 p_t = ...
L_PASS = 0.012             # L ≤ 0.012 合格，否则禁封
S_MAX = 20.0
TAU_PUMP_MAX = 5.0
TAU_CHECK = 1.0            # 关阀检漏时长
TAU_REST = 3.0             # 签放规划静置时长
PM_TOL = 0.0               # 全程 p ≤ pm

# 标定容差（题面）
TOL_P = 3e-3
TOL_L = 2e-3
TOL_TAU = 0.03


# ---------------------------------------------------------------- Thomas

class ThomasPlan:
    """一条三对角直线的 Thomas 预计算系数（矩阵只依赖几何与 dt）。"""

    __slots__ = ("low", "cp", "invm", "invb0")

    def __init__(self, low, diag, up):
        n = len(diag)
        self.low = low[:]            # a[i]，low[0]=0
        cp = [0.0] * n
        invm = [0.0] * n
        invb0 = 1.0 / diag[0]
        cp[0] = up[0] / diag[0] if n > 1 else 0.0
        m = diag[0]
        for i in range(1, n):
            m = diag[i] - low[i] * cp[i - 1]
            invm[i] = 1.0 / m
            cp[i] = up[i] / m if i < n - 1 else 0.0
        self.cp = cp
        self.invm = invm
        self.invb0 = invb0


def thomas_solve_inplace(plan: ThomasPlan, d, x, dp):
    """解三对角；前向消元写入 dp，回代直接写入 x（长度 n）。"""
    n = len(d)
    low = plan.low
    cp = plan.cp
    invm = plan.invm
    dp[0] = d[0] * plan.invb0
    for i in range(1, n):
        dp[i] = (d[i] - low[i] * dp[i - 1]) * invm[i]
    x[n - 1] = dp[n - 1]
    for i in range(n - 2, -1, -1):
        x[i] = dp[i] - cp[i] * x[i + 1]


# 注：引擎内部统一用 self._thomas 对“RHS 缓冲原地变解”的方式求解；
# 上面的独立函数保留给外部批处理使用。


# ---------------------------------------------------------------- 引擎

@dataclass
class StepInfo:
    steps: int = 0
    balance_error: float = 0.0
    m0: float = 0.0
    m1: float = 0.0
    leak_in: float = 0.0
    pump_out: float = 0.0
    q_total: float = 0.0          # 累计边界出壁量（离散）
    curve: list = field(default_factory=list)  # [(t, p), ...]
    aborted: bool = False
    budget: float = 0.0
    new_state: Optional[tuple] = None


class Engine:
    """n×n 单元中心有限体积 + BE-ADI 推进的仿真器。"""

    def __init__(self, n: int = DEFAULT_GRID):
        if n not in GRIDS:
            raise ValueError(f"grid must be one of {GRIDS}")
        self.n = n
        self.h = 1.0 / n
        self.c = [1.0] * (n * n)
        self.p = 1.0
        self.L = 0.0
        self._build_geometry()
        self._plans: dict = {}

    # ---------- 几何与系数 ----------

    def _build_geometry(self):
        n = self.n
        h = self.h
        q0 = int(round(CORE_LO * n))     # 芯块起始单元 i=q0（界面在 q0*h=0.25）
        q1 = int(round(CORE_HI * n))      # 芯块结束（不含） i=q1（界面在 q1*h=0.75）
        self.core_slice = (q0, q1)
        self.d = [[D_WALL] * n for _ in range(n)]  # d[i][j]，i=x
        for i in range(q0, q1):
            row = self.d[i]
            for j in range(q0, q1):
                row[j] = D_CORE

        def harm(a, b):
            return 2.0 * a * b / (a + b)

        # x 面电导 xf[i][j]：面在 i 与 i+1 之间，i=0..n-2
        self.xf = [[0.0] * n for _ in range(n - 1)]
        for i in range(n - 1):
            di = self.d[i]
            dn = self.d[i + 1]
            xfrow = self.xf[i]
            for j in range(n):
                xfrow[j] = harm(di[j], dn[j]) / (h * h)
        # y 面电导 yf[i][j]：面在 j 与 j+1 之间，j=0..n-2
        self.yf = [[0.0] * (n - 1) for _ in range(n)]
        for i in range(n):
            di = self.d[i]
            yrow = self.yf[i]
            for j in range(n - 1):
                yrow[j] = harm(di[j], di[j + 1]) / (h * h)

        # x=0 Robin：q_j = K_j (c[0,j] - p)，
        # 由 D*(c0-cf)/(h/2) = R*(cf-p) 得 K = R D0/(D0 + R h/2) = R D0/(D0+h)
        self.K = [0.0] * n
        self.rb = [0.0] * n     # c 行边界项系数 K/h
        for j in range(n):
            d0 = self.d[0][j]
            k = ROBIN_R * d0 / (d0 + ROBIN_R * h * 0.5)
            self.K[j] = k
            self.rb[j] = k / h
        self.sumK = sum(self.K)
        # p 方程系数：p' = pc*Σ K c0j - bp(S)*p + 10L
        self.pc = P_CAP ** -1 * h          # 10 h
        self.p_self_k = P_CAP ** -1 * h * self.sumK   # 10 h ΣK = 10 K（K 均相时）

    # ---------- 状态工具 ----------

    def inventory(self) -> float:
        return self.h * self.h * sum(self.c) + P_CAP * self.p

    def clone_state(self):
        """提交态快照 (c, p)；漏率 L 由站台层单独持有。"""
        return (list(self.c), self.p)

    def load_state(self, state):
        """载入 (c, p)；兼容 (c, p, L)。"""
        c, p = state[0], state[1]
        if len(c) != self.n * self.n:
            raise ValueError("state grid mismatch")
        self.c = list(c)
        self.p = float(p)
        if len(state) > 2:
            self.L = float(state[2])

    def resample_from(self, c_old, n_old):
        """把旧网格单元中心场双线性插值到本网格（换格时保态）。"""
        if n_old == self.n:
            self.c = list(c_old)
            return
        n = self.n
        ho = 1.0 / n_old
        out = [0.0] * (n * n)
        for i in range(n):
            x = (i + 0.5) / n
            fx = x / ho - 0.5
            i0 = int(math.floor(fx))
            tx = fx - i0
            if i0 < 0:
                i0, tx = 0, 0.0
            elif i0 >= n_old - 1:
                i0, tx = n_old - 2, 1.0
            i1 = i0 + 1
            for j in range(n):
                y = (j + 0.5) / n
                fy = y / ho - 0.5
                j0 = int(math.floor(fy))
                ty = fy - j0
                if j0 < 0:
                    j0, ty = 0, 0.0
                elif j0 >= n_old - 1:
                    j0, ty = n_old - 2, 1.0
                j1 = j0 + 1
                c00 = c_old[i0 * n_old + j0]
                c01 = c_old[i0 * n_old + j1]
                c10 = c_old[i1 * n_old + j0]
                c11 = c_old[i1 * n_old + j1]
                a = c00 * (1 - ty) + c01 * ty
                b = c10 * (1 - ty) + c11 * ty
                out[i * n + j] = a * (1 - tx) + b * tx
        self.c = out

    # ---------- Thomas 计划（按 dt 缓存） ----------

    def _x_plan(self, dt: float, j: int) -> ThomasPlan:
        key = ("x", dt, j)
        plan = self._plans.get(key)
        if plan is not None:
            return plan
        n = self.n
        rb = self.rb[j]
        xf = self.xf
        low = [0.0] * n
        diag = [0.0] * n
        up = [0.0] * n
        # i=0：Robin + 右 x 面
        diag[0] = 1.0 + dt * (xf[0][j] + rb)
        up[0] = -dt * xf[0][j]
        for i in range(1, n - 1):
            xl = xf[i - 1][j]
            xr = xf[i][j]
            low[i] = -dt * xl
            diag[i] = 1.0 + dt * (xl + xr)
            up[i] = -dt * xr
        i = n - 1
        xl = xf[n - 2][j]
        low[i] = -dt * xl
        diag[i] = 1.0 + dt * xl
        plan = ThomasPlan(low, diag, up)
        self._plans[key] = plan
        return plan

    def _y_plan(self, dt: float, i: int) -> ThomasPlan:
        key = ("y", dt, i)
        plan = self._plans.get(key)
        if plan is not None:
            return plan
        n = self.n
        yf = self.yf[i]
        low = [0.0] * n
        diag = [0.0] * n
        up = [0.0] * n
        diag[0] = 1.0 + dt * yf[0]
        up[0] = -dt * yf[0]
        for j in range(1, n - 1):
            yl = yf[j - 1]
            yr = yf[j]
            low[j] = -dt * yl
            diag[j] = 1.0 + dt * (yl + yr)
            up[j] = -dt * yr
        j = n - 1
        yl = yf[n - 2]
        low[j] = -dt * yl
        diag[j] = 1.0 + dt * yl
        plan = ThomasPlan(low, diag, up)
        self._plans[key] = plan
        return plan

    # ---------- 推进 ----------

    def advance(self, S: float, tau: float, L: Optional[float] = None,
                dt: float = 0.01, record: bool = True,
                abort_p_above: Optional[float] = None,
                state: Optional[tuple] = None) -> StepInfo:
        """从当前（或给定）状态推进 tau。

        若给 state=(c,p)，在副本上推进并把新状态放入 StepInfo.new_state，
        不改动 self；否则推进 self 并就地更新 c,p。漏率 L 由参数显式给出。
        """
        if L is None:
            L = self.L
        L = float(L)
        external = state is not None
        if external:
            c = list(state[0])
            p = float(state[1])
        else:
            c = self.c
            p = self.p

        n = self.n
        m0 = self.h * self.h * sum(c) + P_CAP * p
        info = StepInfo()
        info.m0 = m0
        if tau <= 0:
            info.m1 = m0
            info.new_state = (c, p)
            if record:
                info.curve.append((0.0, p))
            return info

        nsteps = max(1, int(round(tau / dt)))
        dt = tau / nsteps
        info = self._integrate(c, p, L, S, tau, dt, nsteps, record,
                               abort_p_above, info, m0)
        p = info.new_state[1]   # _integrate 内的标量 p 更新经 new_state 回传
        if not external:
            self.c = c
            self.p = p
            self.L = L
        return info

    def _y_explicit(self, c, out):
        """Y_c(c)：y 方向扩散显式项（Neumann），写入 out（长度 n²）。"""
        n = self.n
        yf = self.yf
        for i in range(n):
            base = i * n
            yrow = yf[i]
            out[base] = yrow[0] * (c[base + 1] - c[base])
            for j in range(1, n - 1):
                yl = yrow[j - 1]
                yr = yrow[j]
                out[base + j] = (yl * (c[base + j - 1] - c[base + j])
                                 + yr * (c[base + j + 1] - c[base + j]))
            out[base + n - 1] = yrow[n - 2] * (c[base + n - 2] - c[base + n - 1])

    def _x_explicit(self, c, p, out, S, L):
        """X_c(c,p) 写入 out；返回 X_p(c,p)（压力方程右端）。"""
        n = self.n
        xf = self.xf
        rb = self.rb
        K = self.K
        for j in range(n):
            out[j] = xf[0][j] * (c[n + j] - c[j]) + rb[j] * (p - c[j])
            for i in range(1, n - 1):
                idx = i * n + j
                out[idx] = (xf[i - 1][j] * (c[idx - n] - c[idx])
                            + xf[i][j] * (c[idx + n] - c[idx]))
            idx = (n - 1) * n + j
            out[idx] = xf[n - 2][j] * (c[idx - n] - c[idx])
        q = 0.0
        for j in range(n):
            q += K[j] * c[j]
        return 10.0 * self.h * q - 10.0 * (self.h * self.sumK + S) * p + 10.0 * L

    @staticmethod
    def _thomas_buf(plan: ThomasPlan, x, dp):
        """原地 Thomas：x 先是 RHS，解后 x 为解；dp 为工作缓冲。"""
        n = len(x)
        low = plan.low
        cp = plan.cp
        invm = plan.invm
        dp[0] = x[0] * plan.invb0
        for i in range(1, n):
            dp[i] = (x[i] - low[i] * dp[i - 1]) * invm[i]
        x[n - 1] = dp[n - 1]
        for i in range(n - 2, -1, -1):
            x[i] = dp[i] - cp[i] * x[i + 1]

    def _integrate(self, c, p, L, S, tau, dt, nsteps, record,
                   abort_p_above, info, m0):
        """Peaceman–Rachford 二阶 ADI（半步步长 h=dt/2）。

        X = x 向扩散 + x=0 Robin（含与 p 的耦合）+ 压力 ODE 行；
        Y = y 向扩散（Neumann，保守）。
        加权质量恒等式在 PR 两步下给出
            Δ(h²Σc + 0.1p) = Σ dt·(L - S·p_star)
        （p_star 为 X 半隐阶段的中间压力），收支残差为机器精度量级。
        """
        n = self.n
        h = self.h
        half = 0.5 * dt
        dp = [0.0] * n
        xr = [0.0] * n
        yc = [0.0] * (n * n)
        xc = [0.0] * (n * n)
        uflat = [0.0] * (n * n)
        vflat = [0.0] * (n * n)
        budget = 0.0
        leak_in = 0.0
        pump_out = 0.0
        t = 0.0
        aborted = False

        for _k in range(nsteps):
            # ---------- 阶段 1：X 隐式（half），Y 显式 ----------
            self._y_explicit(c, yc)
            sum_Ku = 0.0
            sum_Kv = 0.0
            for j in range(n):
                plan = self._x_plan(half, j)
                rb_j = self.rb[j]
                for i in range(n):
                    idx = i * n + j
                    xr[i] = c[idx] + half * yc[idx]
                self._thomas_buf(plan, xr, dp)
                for i in range(n):
                    uflat[i * n + j] = xr[i]
                u0 = xr[0]
                # 仿射系数 v：行 0 的 p 耦合脉冲 RHS = half*rb_j
                xr[0] = half * rb_j
                for i in range(1, n):
                    xr[i] = 0.0
                self._thomas_buf(plan, xr, dp)
                for i in range(n):
                    vflat[i * n + j] = xr[i]
                sum_Ku += self.K[j] * u0
                sum_Kv += self.K[j] * xr[0]
            d_p = 10.0 * h * sum_Ku + 10.0 * L
            c_p = 10.0 * h * sum_Kv - 10.0 * (h * self.sumK + S)
            p_star = (p + half * d_p) / (1.0 - half * c_p)
            for idx in range(n * n):
                c[idx] = uflat[idx] + vflat[idx] * p_star
            # ---------- 阶段 2：Y 隐式（half），X 显式 ----------
            xp_star = self._x_explicit(c, p_star, xc, S, L)
            for i in range(n):
                base = i * n
                plan = self._y_plan(half, i)
                for j in range(n):
                    xr[j] = c[base + j] + half * xc[base + j]
                self._thomas_buf(plan, xr, dp)
                for j in range(n):
                    c[base + j] = xr[j]
            p = p_star + half * xp_star
            # ---------- 记账与采样 ----------
            t += dt
            budget += dt * (L - S * p_star)
            leak_in += L * dt
            pump_out += S * p_star * dt
            if record:
                info.curve.append((t, p))
            if abort_p_above is not None and p > abort_p_above:
                aborted = True
                break

        m1 = h * h * sum(c) + P_CAP * p
        info.steps = _k + 1
        info.m0 = m0
        info.m1 = m1
        info.balance_error = abs(m1 - m0 - budget)
        info.leak_in = leak_in
        info.pump_out = pump_out
        info.q_total = 0.0
        info.aborted = aborted
        info.new_state = (c, p)
        info.budget = budget
        return info

    # ---------- 高层工作流 ----------

    def run_phase(self, S, tau, L=0.0, dt=0.01, record=True,
                  state=None, abort_p_above=None):
        """在副本或自身上跑一个阶段，返回 (c,p,info)。state=(c,p)。"""
        if state is None:
            info = self.advance(S, tau, L=L, dt=dt, record=record,
                                abort_p_above=abort_p_above)
            return self.c, self.p, info
        info = self.advance(S, tau, L=L, dt=dt, record=record,
                            abort_p_above=abort_p_above, state=state)
        c, p = info.new_state
        return c, p, info

    def closed_response(self, state, tau=TAU_CHECK, dt=0.01):
        """关阀 S=0 阶段：返回 (p_end_L0, kappa=dp_end/dL)。state=(c,p)。"""
        c0, p0 = state
        s0 = (c0, p0)
        _, pe0, _ = self.run_phase(0.0, tau, L=0.0, dt=dt, record=False, state=s0)
        _, pe1, _ = self.run_phase(0.0, tau, L=1.0, dt=dt, record=False, state=s0)
        return pe0, (pe1 - pe0)

    def invert_leak(self, p_obs, state, tau=TAU_CHECK, dt=0.01):
        """线性反演 L。返回 dict(L_raw, L, p_floor, kappa, feasible)。"""
        p_floor, kappa = self.closed_response(state, tau, dt)
        if abs(kappa) < 1e-12:
            raise RuntimeError("sensitivity degenerate")
        L_raw = (p_obs - p_floor) / kappa
        feasible = L_raw >= -1e-7
        L_use = max(0.0, L_raw) if feasible else L_raw
        return {"L_raw": L_raw, "L": L_use, "p_floor": p_floor,
                "kappa": kappa, "feasible": feasible}

    def check_commit(self, p_obs, state, tau=TAU_CHECK, dt=0.01):
        """反演并以所得 L 实际推进关阀阶段（生成提交态）。

        返回 (inv, c_new, p_new, L)；不可行时 c_new/p_new/L 为 None。
        """
        inv = self.invert_leak(p_obs, state, tau, dt)
        if not inv["feasible"]:
            return inv, None, None, None
        L = inv["L"]
        c_new, p_new, info = self.run_phase(
            0.0, tau, L=L, dt=dt, record=True, state=state)
        inv["p_end"] = p_new
        inv["balance_error"] = info.balance_error
        inv["curve"] = info.curve
        return inv, c_new, p_new, L

    def plan_min_tau(self, pm: float, state, L: float,
                     S: float = 10.0, tau_max: float = TAU_PUMP_MAX,
                     rest: float = TAU_REST, dt: float = 0.05,
                     pump_L: float = 0.0, bisect_iters: int = 9):
        """求最小补抽时长 τ∈[0,tau_max]，使补抽后关阀静置 rest 全程 p≤pm。

        补抽阶段按抽排动作语义以 L=pump_L（标定链取 0）推进；
        静置阶段使用存定漏率 L。单调二分求阈值（9 次后区间宽 ≤0.01），
        每次评估带超阈早停；最后在阈值点补一条完整曲线供绘图。
        返回 dict(tau_min, max_p, max_p_time, curve, evaluations, feasible, ...)。
        """
        c0, p0 = state

        def eval_rest(tsup, full_curve=False):
            """补抽 tsup（S）后静置；返回 (max_p, info_rest)。"""
            cp, pp, _ = self.run_phase(
                S, tsup, L=pump_L, dt=dt, record=False, state=(c0, p0))
            _, pr, ri = self.run_phase(
                0.0, rest, L=L, dt=dt, record=True,
                abort_p_above=None if full_curve else pm, state=(cp, pp))
            if ri.aborted:
                return pm + 1.0, ri
            mxp = max(q[1] for q in ri.curve)
            return mxp, ri

        f0, _ = eval_rest(0.0)
        f5, _ = eval_rest(tau_max)
        result = {"pm": pm, "S": S, "rest": rest, "L": L, "dt": dt,
                  "p_at_tau0_max": f0, "p_at_taumax_max": f5}
        if f0 <= pm:
            mxp, ri = eval_rest(0.0, full_curve=True)
            tmx = max(ri.curve, key=lambda q: q[1])[0]
            result.update(tau_min=0.0, max_p=mxp, max_p_time=tmx,
                          curve=ri.curve, evaluations=2, feasible=True,
                          bracket=(0.0, 0.0))
            return result
        if f5 > pm:
            result.update(feasible=False, tau_min=None, curve=[],
                          evaluations=2, reason="no_tau_in_range")
            return result

        # 单调二分：f(τ)=静置全程最大 p；f(0)>pm，f(tau_max)≤pm。
        # b 始终为可行侧，返回 b 即最小 τ 的保守上界（误差 ≤ 区间宽）。
        a, b = 0.0, tau_max
        evaluations = 2
        for _it in range(bisect_iters):
            m = 0.5 * (a + b)
            fm, _ = eval_rest(m)
            evaluations += 1
            if fm <= pm:
                b = m
            else:
                a = m
        tau_star = b
        # 阈值点完整曲线（供绘图与上报；该点为可行侧）
        fmax, ri = eval_rest(tau_star, full_curve=True)
        tmax = max(ri.curve, key=lambda q: q[1])[0]
        result.update(tau_min=tau_star, max_p=fmax, max_p_time=tmax,
                      curve=ri.curve, evaluations=evaluations + 1,
                      feasible=True, bracket=(a, b))
        return result


# ---------------------------------------------------------------- 工厂

def make_engine(n: int = DEFAULT_GRID, backend: str = "auto"):
    """按可用性选择后端：auto/numpy 优先 numpy 向量化，否则纯标准库 PR。"""
    if backend in ("auto", "numpy"):
        try:
            from app.engine_np import NumpyEngine
            return NumpyEngine(n)
        except Exception:
            if backend == "numpy":
                raise
    return Engine(n)


# ---------------------------------------------------------------- 标定序列

def run_calibration(n: int = DEFAULT_GRID, dt_check: float = 0.01,
                    dt_plan: float = 0.05, verbose: bool = False,
                    engine=None):
    """在全新引擎上复现题给标定链路（不触碰站台持久态）。"""
    eng = engine if engine is not None else Engine(n)
    if getattr(eng, "n", n) != n:
        raise ValueError("engine grid mismatch")
    trace = []

    def rec(name, **kw):
        trace.append({"step": name, **kw})
        if verbose:
            print(name, kw)

    # 1) 抽 (10, 0.6) -> p≈0.045
    _, pA, info_pump = eng.run_phase(10.0, 0.6, L=0.0, dt=dt_check)
    state_A = eng.clone_state()
    rec("pump", S=10.0, tau=0.6, p_end=pA, balance_error=info_pump.balance_error,
        expect_p=0.045, tol_p=TOL_P, pass_p=abs(pA - 0.045) <= TOL_P)

    # 2a) 检 p_obs=0.5 -> L_raw<0 -> 无解拒收（状态保持 A）
    inv05 = eng.invert_leak(0.5, state_A, dt=dt_check)
    rec("check_reject_0.5", p_obs=0.5, L_raw=inv05["L_raw"],
        p_floor=inv05["p_floor"], feasible=inv05["feasible"],
        expect="rejected_no_nonnegative_L",
        pass_reject=(not inv05["feasible"] and inv05["L_raw"] < 0))

    # 2b) 检 p_obs=0.529 -> L≈0.008 合格，提交关阀推进态 B
    inv529, cB, pB, LB = eng.check_commit(0.529, state_A, dt=dt_check)
    state_B = (cB, pB)
    rec("check_pass_0.529", p_obs=0.529, L=inv529["L"], p_end=inv529.get("p_end"),
        qualified=(inv529["L"] <= L_PASS + 1e-9), expect_L=0.008, tol_L=TOL_L,
        pass_L=abs(inv529["L"] - 0.008) <= TOL_L,
        balance_error=inv529.get("balance_error"))

    # 3) pm=0.18 -> 最小 τ≈1.48（不改态；从 B 规划）
    plan = eng.plan_min_tau(0.18, state_B, L=LB, dt=dt_plan)
    tau_star = plan["tau_min"]
    rec("pm_plan_0.18", pm=0.18, tau_min=tau_star, max_p=plan["max_p"],
        max_p_time=plan["max_p_time"], feasible=plan["feasible"],
        expect_tau=1.48, tol_tau=TOL_TAU,
        pass_tau=(plan["feasible"] and abs(tau_star - 1.48) <= TOL_TAU),
        evaluations=plan["evaluations"])

    # 4) 再检 p_obs=0.574（从 B，只读反演；禁封不提交）-> L≈0.02
    inv574 = eng.invert_leak(0.574, state_B, dt=dt_check)
    L574 = max(0.0, inv574["L_raw"])
    rec("check_forbid_0.574", p_obs=0.574, L=L574, L_raw=inv574["L_raw"],
        verdict_forbidden=(L574 > L_PASS), expect_L=0.02, tol_L=TOL_L,
        pass_L=abs(L574 - 0.02) <= TOL_L)

    all_pass = all(
        t.get("pass_p", True) and t.get("pass_L", True)
        and t.get("pass_tau", True) and t.get("pass_reject", True)
        for t in trace)
    return {"grid": n, "dt_check": dt_check, "dt_plan": dt_plan,
            "trace": trace, "all_pass": all_pass}


if __name__ == "__main__":
    import json
    import time
    for n in (64, 32):
        for dtc, dtp in ((0.01, 0.02), (0.005, 0.01)):
            t0 = time.perf_counter()
            res = run_calibration(n, dt_check=dtc, dt_plan=dtp)
            wall = time.perf_counter() - t0
            print(f"=== grid {n} dt_check={dtc} dt_plan={dtp} wall={wall:.3f}s "
                  f"all_pass={res['all_pass']}")
            for t in res["trace"]:
                keys = {k: (round(v, 6) if isinstance(v, float) else v)
                        for k, v in t.items()
                        if k in ("step", "p_end", "L_raw", "L", "tau_min",
                                 "max_p", "max_p_time", "feasible", "qualified",
                                 "verdict_forbidden", "pass_p", "pass_L",
                                 "pass_tau", "pass_reject", "balance_error",
                                 "evaluations", "p_floor")}
                print("   ", json.dumps(keys, ensure_ascii=False))
