# 真空管脱氢检漏 · 网页签放台

面向题面物理流程的完整 Web 签放台：二维扩散–腔压耦合仿真 + 抽排/检漏反演/签放规划工作流 +
32/64 阶网格（按 64 阶细格判定）+ 状态持久化（重启保留）+ 中文网页界面 + Docker Compose 一键启动。

数值复现题给标定序列（容差 p±3e-3、L±2e-3、τ±0.03）全部通过，实测：

| 题给序列 | 目标 | 本台实测（64 阶） | 判定 |
|---|---|---|---|
| 抽 `(S=10, τ=0.6)` 末压 p | 0.045 | **0.04544** | ✅ |
| 检漏填末压 `0.5` | 拒（L≥0 无解） | HTTP 422，反演 L_raw=**−0.00807** | ✅ |
| 检漏填末压 `0.529` | L=0.008 合格 | **L=0.007973**，verdict=qualified | ✅ |
| `pm=0.18` 求最小补抽 τ | 1.48 | **τ\*=1.4844**，静置 3 全程 max p=0.1794≤0.18 | ✅ |
| 再检漏填末压 `0.574` | L=0.02 禁封 | **L=0.019974**，verdict=seal_forbidden | ✅ |

质量收支残差 ≈ 1e-15（要求 ≤1e-7）；规划请求端到端耗时约 **1.0 s**（纯标准库后端实测 1.02 s，
numpy 后端 1.01 s）；服务进程在跑完金标准序列后 RSS ≈ **38 MiB**（纯标准库；冷启动约 14 MiB，
numpy 后端约 37 MiB），自测进程峰值 47 MiB，均在 64 MiB 预算内。

验证报告：[`VERIFICATION.md`](VERIFICATION.md)（进程内 4 组后端×网格 + 状态机 + 持久化 + 坏参）、
[`VERIFICATION-HTTP.md`](VERIFICATION-HTTP.md)（真实 HTTP 端到端金标准序列）。

---

## 1. 物理模型与数值实现

- 计算域：壁 `[0,1]²`；芯 `[1/4,3/4]²`（n=32/64 时芯块恰好对齐单元面：`[n/4, 3n/4)`）。
- 扩散系数：**芯 D=0.02（慢扩散储氢区），其余壁/外层 D=1**（题面“芯…取 D=0.02、余 1”）。
  芯/壁界面采用有限体积面调和平均，保证 `-D∇c` 法向通量连续。
- 方程：`c_t = ∇·(D∇c)`；初态 `c=p=1, L=0`。
- 边界：`x=0` 壁面出壁通量 `q = 2(c−p)`（Robin，按单元中心–面扩散阻力等效为
  `q_j = K_j(c_{0j}−p)`，`K = 2D₀/(D₀+h)`，h=1/n）；其余三壁零通量（Neumann）。
- 腔压收支：`0.1 p_t = ∫₀¹ q dy − S p + L`。
- 离散：n×n 单元中心有限体积；时间为 **Peaceman–Rachford 二阶 ADI**（x 向隐式含 Robin–p 耦合与
  压力 ODE 行，y 向隐式纯扩散；半步步长 h=dt/2），无条件稳定。
  - 纯 Python 标准库后端：逐线 Thomas 算法（`app/engine.py`）。
  - numpy 向量化后端：批量沿轴 Thomas（`app/engine_np.py`），结果与纯后端逐位一致；
    numpy 不可用时工厂自动回退纯后端。
- **质量守恒**：离散加权恒等式
  `Δ(h²Σc + 0.1p) = Σ dt·(L − S·p_star)` 逐步望远镜成立，
  站台报告的 `balance_error` 为机器精度量级（实测 ≤ 3e-15）。
- **检漏反演**：系统对 L 线性，关阀（S=0, τ=1）末压满足 `p_end(L)=p₀+κL`，
  由 L=0 与 L=1 两次推进求 `(p₀, κ)`，故 `L=(p_obs−p₀)/κ`。
  `L_raw<0` 即 L≥0 约束下无解 → 拒收；`0≤L≤0.012` 合格并以该 L 实际推进关阀 1 单位、提交新态；
  `L>0.012` 判禁封，只返回判定、不提交、不覆盖原态。
- **签放规划**：仅合格后可用。从当前提交态 B（=0.529 合格检漏后的关阀推进态，p=0.529）出发，
  对 `τ∈[0,5]` 以 S=10 补抽（抽排动作语义，补抽段 L=0），再关阀 S=0 静置 3 且使用存定 L=0.00797，
  要求**全程** `p≤pm`；单调二分 9 次（区间宽 ≤0.01）+ 超阈早停求最小 τ；规划全程使用副本，不改态。

> 状态链是复现题给四个数字的关键：`抽(10,0.6)` 得态 A（p≈0.0454）→ `检0.5` 因 L<0 被拒、A 保留 →
> `检0.529` 得 L≈0.008 并提交关阀 τ=1 态 B（p=0.529）→ `pm=0.18` 从 B 求 τ\*≈1.48（不改态）→
> `再检0.574` 从 B 反演得 L≈0.02 禁封、B 保留。本实现与该链条逐一吻合。

## 2. 目录结构

```
/workspace
├── Dockerfile                # python:3.12-slim + requirements（numpy 可选加速）
├── docker-compose.yml        # 启动签放台，映射 8000/8080，挂载 ./data 持久化
├── requirements.txt          # numpy（缺失时自动回退纯标准库）
├── .dockerignore / .gitignore
├── README.md
├── VERIFICATION.md           # 进程内自测报告（引擎×后端×网格 + 状态机 + 持久化 + 坏参）
├── VERIFICATION-HTTP.md     # HTTP 端到端金标准序列报告
├── scripts/verify.py         # 复现/自测脚本（支持 --outdir/--base-url/--backend/--grids）
├── data/.gitkeep             # 运行时 state.json 目录（compose 挂载点）
└── app/
    ├── engine.py             # 有限体积 + PR-ADI 纯标准库引擎、反演、τ 搜索、标定序列、工厂
    ├── engine_np.py          # numpy 向量化同数学后端
    ├── station.py            # 状态机、判定、JSON 持久化、错误码
    ├── server.py             # stdlib HTTP 服务（API + 静态前端，多端口）
    └── web/                  # 中文单页签放台（index.html / app.js / style.css，无外部依赖）
```

## 3. 快速启动

### 方式 A：Docker Compose（题面指定方式）

```bash
cd /workspace
docker compose up --build -d
docker compose ps
curl http://127.0.0.1:8000/api/health
# 浏览器打开 http://localhost:8000 （或 http://localhost:8080）
```

- 容器内同时监听 **8000**（主）与 **8080**，compose 均已映射到宿主。
- 镜像基于 `python:3.12-slim` 且**不安装任何第三方包**（默认 `STATION_BACKEND=pure`，
  纯标准库 PR-ADI 后端完整实现全部数值与工作流），构建只需拉取基础镜像，离线/弱网环境也可构建；
  状态写入容器 `/data/state.json`，挂载宿主 `./data`；`docker compose restart` / 重建容器后
  网格选择、合格 L、签放状态与 c 场自动恢复（已实测杀进程重启后完整保留）。
- 如需 numpy 向量化加速：按 `Dockerfile` 内注释启用 pip 安装，并把 compose 的
  `STATION_BACKEND` 改为 `auto`（代码亦支持 `STATION_BACKEND=numpy`）。
- 健康检查：`GET /api/health`（compose healthcheck 每 5 s）。

### 方式 B：本机直接运行（仅需 Python 3.10+ 标准库）

```bash
cd /workspace
python3 -m app.server                 # 默认 0.0.0.0:8000,8080
# 自定义：
STATION_PORTS=8000 STATION_HOST=127.0.0.1 \
STATION_STATE=/tmp/station-state.json STATION_BACKEND=auto \
  python3 -m app.server
```

`STATION_BACKEND`：`auto`（有 numpy 用向量化后端，否则纯标准库）、`numpy`、`pure`。
本机若已 `pip install numpy`（或用户站点可见）则自动启用加速。

### 方式 C：只跑数值复现脚本

```bash
# 进程内全量自测（默认 auto+pure 后端、64+32 网格；报告写 /workspace/VERIFICATION.md）
python3 scripts/verify.py

# 指定私有输出目录（默认 mktemp -d /tmp/solo-check.XXXXXXXX，结束清理）
python3 scripts/verify.py --outdir /tmp/solo-check-manual --keep-outdir

# 对已启动的服务做 HTTP 端到端自测（含坏参/拒收/禁封/持久化字段）
python3 scripts/verify.py --base-url http://127.0.0.1:8000 \
  --report /workspace/VERIFICATION-HTTP.md
```

## 4. 网页操作

浏览器打开后为三步工作台 + 可视化：

1. 顶部切换 **32 阶 / 64 阶·细格判定**（选择持久化），或 **↺ 复位**（c=p=1, L=0 未检，保留网格）；
   **▶ 标定序列自检** 一键在沙箱引擎复现题给整条序列并给出容差判定表。
2. 卡片①**抽排推进**：填 S、τ → 推进，显示 p_end、收支残差、步数、耗时与 p(t) 曲线。
3. 卡片②**抽后检漏**：填关阀末压 p_end（附 0.5 / 0.529 / 0.574 样例快捷按钮）→
   显示反演 L 与「合格准予签放 / 禁封 / 无解拒收」；右侧热图实时显示 c 场
   （黄虚线框为芯区，青色线为 x=0 出壁面）。
4. 卡片③**签放规划**：合格后填 pm（附 0.18 样例）→ 显示最小 τ、静置曲线与 pm 阈值线、最大 p 时刻。
5. 右下为操作审计流；顶部状态条显示 p、L、签放徽章、收支残差、后端/网格。

## 5. HTTP API 契约

所有请求/响应均为 JSON（`Content-Type: application/json`）；错误体：
`{"ok":false,"error":{"code":"...","message":"..."}, ...诊断字段}`。
跨域已放行（`Access-Control-Allow-Origin: *`，支持 OPTIONS）。

| 方法 路径 | 请求体 | 成功响应要点 / 状态 |
|---|---|---|
| `GET /api/health` | — | `{ok,status,grid,backend,p,L,verdict,uptime_s}` |
| `GET /api/state` | — | 完整站台状态：`grid,backend,p,L,L_threshold,checked,qualified,verdict,last_check,history,config` |
| `GET /api/field` | — | `{n,c:[...n²],core:[0.25,0.75]}`，c 扁平序 `c[i*n+j]`（i=x，j=y） |
| `GET /api/config` | — | 模型常量与容差 |
| `POST /api/reset` | `{}` | 复位为初态（保留网格），返回新 state |
| `POST /api/grid` | `{"grid":32\|64}` | 切格并双线性重采样 c；非法值 **400** `bad_parameter` |
| `POST /api/pump` | `{"S":10,"tau":0.6}` | `200 {accepted,p_end,balance_error,steps,wall_s,curve,state}`；S∉(0,20] 或 τ∉(0,5] → **400** |
| `POST /api/check` | `{"p_end":0.529}` | 见下三种判定 |
| `POST /api/plan` / `POST /api/pm` | `{"pm":0.18}` | `200 {tau_min,max_p,max_p_time,bracket,curve,state_changed:false,...}` |
| `POST /api/calibration` | `{}` | 沙箱复现整条标定链 `{all_pass,trace:[...],wall_s,backend,grid}`，不改站台态 |

`POST /api/check` 的三种业务结果：

- **无解拒收**（如 p_end=0.5）：HTTP **422** `error.code="no_feasible_leak"`，
  负载含 `result.{p_floor_L0,kappa,L_raw,feasible:false,verdict:"rejected"}`；站台态不变。
- **合格**（如 0.529）：HTTP **200** `verdict="qualified", accepted=true, seal_allowed=true,
  state_committed=true, L≈0.00797`，并提交关阀 τ=1 态、存 L、置 qualified。
- **禁封**（如 0.574）：HTTP **200** `verdict="seal_forbidden", accepted=false, seal_allowed=false,
  state_committed=false, L≈0.01997`；不提交、不覆盖合格态（仍 L≈0.008、qualified=true）。
- 坏参（非数、负数等）：HTTP **400** `bad_parameter`，状态不变。

`POST /api/plan`：未合格 → HTTP **409** `not_qualified`；pm≤0/非数 → **400**；
[0,5] 内无解（pm 过小）→ HTTP **422** `no_solution`（附 τ=5 时最大 p）；成功则不改态。

### 金标准 curl 序列（全新服务）

```bash
B=http://127.0.0.1:8000
curl -s -X POST $B/api/reset -H 'Content-Type: application/json' -d '{}'
curl -s -X POST $B/api/pump  -H 'Content-Type: application/json' -d '{"S":10,"tau":0.6}' | python3 -m json.tool
#   -> p_end ≈ 0.04544
curl -s -i -X POST $B/api/check -H 'Content-Type: application/json' -d '{"p_end":0.5}'   # 422 拒收
curl -s -X POST $B/api/check -H 'Content-Type: application/json' -d '{"p_end":0.529}' | python3 -m json.tool
#   -> verdict qualified, L ≈ 0.00797
curl -s -X POST $B/api/plan  -H 'Content-Type: application/json' -d '{"pm":0.18}' | python3 -m json.tool
#   -> tau_min ≈ 1.484, max_p ≈ 0.1794
curl -s -X POST $B/api/check -H 'Content-Type: application/json' -d '{"p_end":0.574}' | python3 -m json.tool
#   -> verdict seal_forbidden, L ≈ 0.01997
```

或直接运行 `python3 scripts/verify.py --base-url $B` 自动断言全部容差与状态保持。

## 6. 资源与可靠性

- 运行时仅需 Python 3.10+ 标准库（Docker 镜像零第三方依赖，Compose 默认 pure 后端）；
  numpy 为可选加速（`requirements.txt` + `app/engine_np.py`，`STATION_BACKEND=auto` 时自动启用，
  缺失即回退纯后端，两后端标定结果逐位一致）。专用进程 HTTP 实测：抽排 0.07 s、检漏 0.2–0.6 s、
  规划约 1.0 s。
- 单进程多线程 HTTP（`ThreadingHTTPServer`），站台状态由可重入锁保护；状态文件原子替换
  （`state.json.tmp` + `os.replace`），损坏文件自动备份并以初态启动。
- 每个仿真阶段都返回 `balance_error`；自测断言其 ≤1e-7（实测 1e-15 量级）。
- 前端无任何外部 CDN/字体依赖，离线可用；热图用 ImageData + Canvas 绘制，曲线 Canvas 绘制。

## 7. 已执行的验证

- `python3 scripts/verify.py`（进程内）：auto(numpy) 与 pure 后端 × 64/32 网格共 4 组标定全部通过；
  Station 金标准序列、禁封保态、重启持久化（c 场逐元素一致）、7/7 坏参拒绝、RSS 47 MiB（含 numpy
  的验证进程）全部通过 → [`VERIFICATION.md`](VERIFICATION.md)。
- `python3 scripts/verify.py --base-url ...`（HTTP）：numpy 服务 15 个用例全部 OK，含 5 个负向/前置用例；
  规划端到端 1.01 s → [`VERIFICATION-HTTP.md`](VERIFICATION-HTTP.md)。
- 纯标准库后端单独起服务（`STATION_BACKEND=pure`）跑同一 HTTP 套件同样 15/15 通过、规划 1.02 s
  → [`VERIFICATION-HTTP-PURE.md`](VERIFICATION-HTTP-PURE.md)；杀进程重启后状态完整恢复。
- `node --check app/web/app.js` 通过；`docker-compose.yml` YAML 校验通过。
- 本沙箱无 Docker 守护进程，未在此处实际 `docker build`；Dockerfile/compose 按标准
  python:3.12-slim + compose v2 编写，可在有 Docker 的环境直接 `docker compose up --build`。
