"""
numpy 向量化后端：与 app.engine.Engine 完全相同的 Peaceman–Rachford ADI
离散与工作流，仅把逐线 Thomas 扫掠改为沿轴批量求解。

仅依赖 numpy（Docker 镜像中通过 requirements.txt 安装）；
numpy 不可用时工厂自动回退到纯标准库 Engine。
"""

from __future__ import annotations

import numpy as np

from .engine import (Engine, ThomasPlan, P_CAP, L_PASS,  # noqa: F401
                     CORE_LO, CORE_HI, D_CORE, D_WALL, ROBIN_R)


class VecThomas:
    """沿指定轴批量求解三对角系统；矩阵系数固定时预计算 Thomas 修正量。"""

    def __init__(self, low, diag, up, axis):
        self.low = low
        self.axis = axis
        n = diag.shape[axis]
        cp = np.zeros_like(diag)
        invm = np.zeros_like(diag)
        invb0 = 1.0 / np.take(diag, 0, axis=axis)
        if axis == 0:
            cp[0, :] = up[0, :] / diag[0, :]
            for i in range(1, n):
                m = diag[i, :] - low[i, :] * cp[i - 1, :]
                invm[i, :] = 1.0 / m
                if i < n - 1:
                    cp[i, :] = up[i, :] / m
        else:
            cp[:, 0] = up[:, 0] / diag[:, 0]
            for j in range(1, n):
                m = diag[:, j] - low[:, j] * cp[:, j - 1]
                invm[:, j] = 1.0 / m
                if j < n - 1:
                    cp[:, j] = up[:, j] / m
        self.cp = cp
        self.invm = invm
        self.invb0 = invb0
        self.n = n

    def solve(self, d):
        axis = self.axis
        dp = np.empty_like(d)
        x = np.empty_like(d)
        if axis == 0:
            dp[0, :] = d[0, :] * self.invb0
            for i in range(1, self.n):
                dp[i, :] = (d[i, :] - self.low[i, :] * dp[i - 1, :]) * self.invm[i, :]
            x[self.n - 1, :] = dp[self.n - 1, :]
            for i in range(self.n - 2, -1, -1):
                x[i, :] = dp[i, :] - self.cp[i, :] * x[i + 1, :]
        else:
            dp[:, 0] = d[:, 0] * self.invb0
            for j in range(1, self.n):
                dp[:, j] = (d[:, j] - self.low[:, j] * dp[:, j - 1]) * self.invm[:, j]
            x[:, self.n - 1] = dp[:, self.n - 1]
            for j in range(self.n - 2, -1, -1):
                x[:, j] = dp[:, j] - self.cp[:, j] * x[:, j + 1]
        return x


class NumpyEngine(Engine):
    """numpy 批量 PR-ADI；公共 API 与 Engine 一致，c 仍以扁平 list 对外。"""

    def __init__(self, n: int = 64):
        super().__init__(n)
        self._np_geom()
        self._np_plans = {}

    def _np_geom(self):
        n = self.n
        h = self.h
        self.NXF = np.asarray(self.xf, dtype=np.float64)   # (n-1, n) [i_face, j]
        self.NYF = np.asarray(self.yf, dtype=np.float64)   # (n, n-1) [i, j_face]
        self.NRB = np.asarray(self.rb, dtype=np.float64)   # (n,)
        self.NK = np.asarray(self.K, dtype=np.float64)     # (n,)
        self.NSUMK = float(self.NK.sum())
        self.NH = h

    def _x_thomas(self, hs):
        key = ("x", round(hs, 12))
        plan = self._np_plans.get(key)
        if plan is not None:
            return plan
        n = self.n
        hstep = hs
        low = np.zeros((n, n))
        diag = np.zeros((n, n))
        up = np.zeros((n, n))
        xff = self.NXF
        rb = self.NRB
        diag[0, :] = 1.0 + hstep * (xff[0, :] + rb)
        up[0, :] = -hstep * xff[0, :]
        for i in range(1, n - 1):
            xl = xff[i - 1, :]
            xr = xff[i, :]
            low[i, :] = -hstep * xl
            diag[i, :] = 1.0 + hstep * (xl + xr)
            up[i, :] = -hstep * xr
        low[n - 1, :] = -hstep * xff[n - 2, :]
        diag[n - 1, :] = 1.0 + hstep * xff[n - 2, :]
        plan = VecThomas(low, diag, up, axis=0)
        self._np_plans[key] = plan
        return plan

    def _y_thomas(self, hs):
        key = ("y", round(hs, 12))
        plan = self._np_plans.get(key)
        if plan is not None:
            return plan
        n = self.n
        hstep = hs
        yff = self.NYF  # (n, n-1)
        low = np.zeros((n, n))
        diag = np.zeros((n, n))
        up = np.zeros((n, n))
        diag[:, 0] = 1.0 + hstep * yff[:, 0]
        up[:, 0] = -hstep * yff[:, 0]
        for j in range(1, n - 1):
            yl = yff[:, j - 1]
            yr = yff[:, j]
            low[:, j] = -hstep * yl
            diag[:, j] = 1.0 + hstep * (yl + yr)
            up[:, j] = -hstep * yr
        low[:, n - 1] = -hstep * yff[:, n - 2]
        diag[:, n - 1] = 1.0 + hstep * yff[:, n - 2]
        plan = VecThomas(low, diag, up, axis=1)
        self._np_plans[key] = plan
        return plan

    def _y_explicit_np(self, C):
        Yc = np.empty_like(C)
        yf = self.NYF
        Yc[:, 0] = yf[:, 0] * (C[:, 1] - C[:, 0])
        Yc[:, 1:-1] = (yf[:, :-1] * (C[:, :-2] - C[:, 1:-1])
                       + yf[:, 1:] * (C[:, 2:] - C[:, 1:-1]))
        Yc[:, -1] = yf[:, -1] * (C[:, -2] - C[:, -1])
        return Yc

    def _x_explicit_np(self, C, p, S, L):
        Xc = np.empty_like(C)
        xf = self.NXF
        Xc[0, :] = xf[0, :] * (C[1, :] - C[0, :]) + self.NRB * (p - C[0, :])
        Xc[1:-1, :] = (xf[:-1, :] * (C[:-2, :] - C[1:-1, :])
                       + xf[1:, :] * (C[2:, :] - C[1:-1, :]))
        Xc[-1, :] = xf[-1, :] * (C[-2, :] - C[-1, :])
        Xp = (10.0 * self.NH * float(np.sum(self.NK * C[0, :]))
              - 10.0 * (self.NH * self.NSUMK + S) * p + 10.0 * L)
        return Xc, Xp

    def _integrate(self, c, p, L, S, tau, dt, nsteps, record,
                   abort_p_above, info, m0):
        n = self.n
        h = self.h
        half = 0.5 * dt
        xplan = self._x_thomas(half)
        yplan = self._y_thomas(half)
        C = np.asarray(c, dtype=np.float64).reshape(n, n)
        p = float(p)
        budget = 0.0
        leak_in = 0.0
        pump_out = 0.0
        t = 0.0
        aborted = False
        curve = info.curve

        for _k in range(nsteps):
            # 阶段 1：X 隐式 + Y 显式，仿射解 C* = U + V·p_star
            Yc = self._y_explicit_np(C)
            U = xplan.solve(C + half * Yc)
            Dv = np.zeros_like(C)
            Dv[0, :] = half * self.NRB
            V = xplan.solve(Dv)
            u0 = U[0, :]
            v0 = V[0, :]
            sum_Ku = float(np.sum(self.NK * u0))
            sum_Kv = float(np.sum(self.NK * v0))
            d_p = 10.0 * h * sum_Ku + 10.0 * L
            c_p = 10.0 * h * sum_Kv - 10.0 * (h * self.NSUMK + S)
            p_star = (p + half * d_p) / (1.0 - half * c_p)
            Cstar = U + V * p_star
            # 阶段 2：Y 隐式 + X 显式
            Xc, xp_star = self._x_explicit_np(Cstar, p_star, S, L)
            C = yplan.solve(Cstar + half * Xc)
            p = p_star + half * xp_star
            # 记账
            t += dt
            budget += dt * (L - S * p_star)
            leak_in += L * dt
            pump_out += S * p_star * dt
            if record:
                curve.append((t, p))
            if abort_p_above is not None and p > abort_p_above:
                aborted = True
                break

        c[:] = C.reshape(-1).tolist()
        m1 = h * h * float(C.sum()) + P_CAP * p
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
