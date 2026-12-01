# 拼接屏色表切换与跨屏验收

色差单位为 ΔE，时刻为秒。load 只说明色表留存。active 说明实屏采用的图源档与色表。

`inputs/site.json` 存放站点设备、业务角色和现场参数。`inputs/events.jsonl` 每行一个 JSON 对象，`received`、`source`、`kind`、`data` 分别表示接收时刻、发送方、消息分类和字段。消息里的现场时刻可能早于系统接收。相同接收时刻按文件先后读取。

## 设备消息复放

兼容 Python 3.11，依赖由标准库提供。复放程序可写入标准输出，也可用 `--port` 连接本机监听程序。消息按接收顺序发送，接收时刻作为数据保留。

```sh
python3 device_feed.py inputs/events.jsonl
python3 device_feed.py inputs/events.jsonl --port 9000
```

## 配置与验收服务（acceptance_service.py）

把联调显示端（屏）、移动比色探头（探头）和远端验收席（desk）合成到同一套事件溯源
配置服务。服务区分两个时间概念：

* **接收时刻 `received`**：消息进入系统的时刻，决定某条证据在历史视图里是否可见
  （迟到记录在到达前不可见）。
* **现场时刻 `at`/`actual`**：测量或激活真实发生的时刻，用于和激活时刻、标定窗口比较。

### 拼接缝（edge）状态语义

| 状态 | 含义 | 重新成立所需的实测 |
| --- | --- | --- |
| `comparable` | 有与两侧当前激活档/色表逐位匹配、落在校定窗口内且 ΔE 达标的实测 | 维持现状即可 |
| `mode_mismatch` | 两侧图源档不一致（如 hdr 对 sdr），同白点旧证明不能跨档签收 | 统一图源档后重测 |
| `stale` | 实测对应旧色表，某侧色表变更后相邻两缝同时失去适用条件 | 在新色表下重测 |
| `over_tolerance` | 当前色表实测 ΔE 超过容许差值 | 返调超差侧后重测 |
| `no_read` | 双屏同档但没有合格实测 | 安排探头实测 |
| `offline_uncertain` | 涉及离线屏；探头达标实读可保留为老状态依据，否则只能单屏查看 | 屏重连上报，必要时重测 |

关键规则：

* `load` 受 `slots` 限制：单槽屏（如 M）无法装备用表，load 新表即淘汰旧留存；
  双槽屏（L、R）可保留一张备用表。`active` 才代表实屏当前采用状态。
* 探头标定有效不等于当前图源用同一种传递特性：实测必须同时匹配档、两侧色表和标定窗口。
* 屏离线后可能已激活新色表也可能仅保存；未重连前状态一律为 `offline_uncertain`，
  探头在标定窗口内的达标实读会作为老状态依据放进 `current_read`，并给出仍可单屏查看的屏。
* 过时探头记录（标定超窗 `uncalibrated`、色表已替换 `superseded_lut`）可解释旧版本，
  不能充作当前实测。
* 验收会话（sign）在签收时冻结证据快照，之后任何色表变更都不改变已交会话。
* 显示申请到 `by` 时刻按当时证据判定，事后恢复不能追认过期申请；返调申请则持续跟踪
  激活是否按时、相邻缝重测是否补齐。

### 单探头实测计划

`measurement_plan` / `display_plan` 兼顾三件事：正显示验收样片的区域（未到目标档的屏
产生阻塞）、各屏能否准备备用表（`can_prestage`）、从一条缝移动到另一条所需时间
（`move_s`）。计划结束时刻落在所有标定窗口外时标记 `recalibration_required`。
返调一处需要重测时，不经过该屏的其他缝保留原有效档下的可比较性。

### 命令行

```sh
# 复放整段轨迹并输出整站 JSON 报告（屏、探头、拼接缝、申请、计划、会话）
python3 -I acceptance_service.py replay inputs/events.jsonl

# 只看某个接收时刻的历史视图（已交会话按当时证据查询）
python3 -I acceptance_service.py replay inputs/events.jsonl --at 31

# 单条拼接缝：现在能否作参考、老状态依据、什么实测让比较重新成立
python3 -I acceptance_service.py edge inputs/events.jsonl --edge L/M --at 45

# 探头回报：当前位置、标定窗口、各缝最新实测、过时记录清单
python3 -I acceptance_service.py probe inputs/events.jsonl

# TCP 接入：服务监听，device_feed 连接发送，连接结束后输出报告
python3 -I acceptance_service.py serve --port 9000
python3 device_feed.py inputs/events.jsonl --port 9000

# 管理员登记新显示器、提交显示/返调申请（输出可直接进消息流的 JSON 帧）
python3 -I acceptance_service.py register-screen X 2
python3 -I acceptance_service.py request q1 hdr L/M M/R --by 90 --tolerance 2.0
python3 -I acceptance_service.py retune q2 M M3 M4 --by 120
```

管理员也可直接用 Python API：`register_screen`、`connect_edge`、
`submit_display_request`、`submit_retune_request`，与设备消息走同一套校验。

## 测试

`run_tests.py` 显式把仓库根目录加入 `sys.path`，因此在隔离模式（忽略 cwd 与
`PYTHONPATH` 的 `python3 -I`）下也能运行：

```sh
python3 -I run_tests.py
python3 -m unittest discover -s tests -v
```
