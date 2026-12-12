# 拉压台测力探头试跑/联调服务

## 背景与问题根因

拉压台把 A、B 两款测力探头的插件装在一起后，对 A 去皮，B 的读数也跟着变。
根因是 **ELF 同名全局符号介入（symbol interposition）**：

- 两套插件导出完全相同的全局符号 `probe_tare` / `probe_convert`；
- 混跑（同一进程、`RTLD_GLOBAL` 装入）时，glibc 动态链接器按**装入顺序**
  把同名符号解析到**最先装入**的那个库，后装库的同名函数永远不会被调用；
- 两路拿到的是同一个函数地址，零点又是该库内部的静态变量，于是
  “给 A 去皮”实际上改了先装库的零点，B 的换算结果一起被污染。

本服务把该现象做成可重复的**试跑 API**，并提供隔离模式作为对照。
另有**联调 API**：拉断试样时核实副屏有没有抢走记录机的峰值点——
记录机与副屏两个 ELF 样例进程共读一条管道 / 分送各收一份，
逐点由原插件换算，可查两端实读点号、力值与记录机峰值。

## 规则约定

| 项 | A 插件 | B 插件 |
|---|---|---|
| 换算倍率 | 2 | 3 |
| 库文件 | `lib/libprobe_a.so` | `lib/libprobe_b.so` |
| Build ID（固定） | `aaaa…aaaa`（20 字节） | `bbbb…bbbb`（20 字节） |

- 每轮试跑启动全新 worker 进程，两路零点初值均为 **0**；
- **混跑 mixed**：两套库按请求指定的 `load_order` 装进同一进程，
  两路实际都调用先装库的同名函数（同一进程号、同一 Build ID）；
- **隔离 isolated**：每路一个独立进程，只装入自己的库（`RTLD_LOCAL`），
  交错执行去皮/换算时各自保留零点；
- 每笔操作都返回**执行进程号 `pid`** 与**实际执行函数所属库的
  `function_build_id`**；换算操作还返回读数 `reading`。
  Build ID 由 worker 用 `dladdr()` 从**实际被调用的函数地址**反查所属
  ELF 再解析 `NT_GNU_BUILD_ID` 得到——即使读数为 0，库来源也是实测的，
  而不是按通道名推断；
- 试跑报告的 `loaded_libraries` 列出每个进程**实际装入并已映射**
  （经 `/proc/self/maps` 核对）的库。

标准操作序列（两路按 A、B 顺序先读原码 10，用原码 4 给 A 去皮，再各读原码 10）：

| 模式 / 装载顺序 | 四次换算读数 | 每笔调用实际所属库 |
|---|---|---|
| 混跑，A 先装 | **20, 20, 12, 12** | 全部 A |
| 混跑，B 先装 | 30, 30, 18, 18 | 全部 B |
| 隔离 | **20, 30, 12, 30** | A 路→A，B 路→B |

## 目录结构

```
.
├── app/                    Python 服务（仅标准库）
│   ├── server.py           HTTP 服务：试跑 /api/runs + 联调 /api/joint/*
│   ├── runner.py           probe_worker 子进程编排与请求校验
│   ├── joint.py            联调会话编排（记录机/副屏进程、共读/分送、积压补显）
│   └── build_id.py         纯 Python ELF Build ID 读取（服务侧核对）
├── native/                 Linux ELF 样例源码
│   ├── probe.h             插件 ABI
│   ├── probe_a.c           A 插件（倍率 2，固定 Build ID）
│   ├── probe_b.c           B 插件（倍率 3，固定 Build ID）
│   ├── worker.c            试跑执行器 probe_worker（dlopen/dlsym/dladdr）
│   ├── joint_common.{c,h}  联调公共组件（Build ID 实测、插件装入、行读取）
│   ├── recorder.c          记录机样例（逐点记录、峰值、不漏不重自校验）
│   └── display.c           副屏样例（逐点显示、ARM 已读未显示调试钩子）
├── lib/                    构建产物：两套 .so
├── bin/                    构建产物：probe_worker / recorder / display（Linux ELF）
├── examples/               试跑与联调请求样例
├── tests/                  test_trial.py（试跑 16 项）+ test_joint.py（联调 17 项）
├── Makefile
├── Dockerfile
└── docker-compose.yml
```

## 本地构建与运行

```bash
make                          # 构建 lib/*.so 与 bin/ 下全部 Linux ELF
python3 -m app.server         # 启动服务，监听 0.0.0.0:8080
python3 -m unittest discover -s tests -v   # 运行全部测试（33 项）
bash scripts/demo.sh          # 试跑演示（服务启动后另开终端执行）
bash scripts/demo_joint.sh    # 联调演示（共读 + 分送暂停/强停/重启）
```

## 通过 Docker Compose 启动

```bash
docker compose up --build     # 镜像内完成 make 构建并启动服务
curl http://127.0.0.1:8080/healthz
```

## API

### `POST /api/runs` —— 提交一轮试跑

请求字段：

- `mode`：`"mixed"`（混跑）或 `"isolated"`（隔离）；
- `load_order`：`["A","B"]` 的一个排列，指定插件装载顺序；
- `operations`：按顺序执行的操作数组，每项为
  `{"channel": "A"|"B", "operation": "tare"|"convert", "raw_code": <整数>}`。

```bash
curl -s -X POST http://127.0.0.1:8080/api/runs \
  -H 'Content-Type: application/json' \
  --data-binary @examples/mixed_a_first.json
```

混跑（A 先装）响应（节选）：

```json
{
  "mode": "mixed",
  "load_order": ["A", "B"],
  "processes": [172],
  "loaded_libraries": [
    {"pid": 172, "channel": "A", "path": ".../libprobe_a.so",
     "build_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "mapped": true},
    {"pid": 172, "channel": "B", "path": ".../libprobe_b.so",
     "build_id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "mapped": true}
  ],
  "operations": [
    {"seq": 0, "channel": "A", "operation": "convert", "raw_code": 10,
     "pid": 172, "function_build_id": "aaaa...", "reading": 20},
    {"seq": 1, "channel": "B", "operation": "convert", "raw_code": 10,
     "pid": 172, "function_build_id": "aaaa...", "reading": 20},
    {"seq": 2, "channel": "A", "operation": "tare", "raw_code": 4,
     "pid": 172, "function_build_id": "aaaa..."},
    {"seq": 3, "channel": "A", "operation": "convert", "raw_code": 10,
     "pid": 172, "function_build_id": "aaaa...", "reading": 12},
    {"seq": 4, "channel": "B", "operation": "convert", "raw_code": 10,
     "pid": 172, "function_build_id": "aaaa...", "reading": 12}
  ]
}
```

注意 seq 1、4 是 **B 通道**的操作，但 `function_build_id` 是 A 库——
这就是“给 A 去皮、B 读数跟着变”的直接证据。隔离模式下两路 `pid` 不同，
各自操作的 Build ID 分别指向自己的库，读数为 20、30、12、30。

### `GET /healthz`

返回 worker 路径与两套插件库的倍率、Build ID（服务侧独立解析 ELF 核对），
以及联调样例 `bin/recorder`、`bin/display` 的就绪情况。

## 联调 API（记录机 / 副屏）

拉断试样时，试验员可用联调 API 核实副屏有没有抢走记录机的峰值点。
每轮联调一个会话：选定**共读 `shared` 或分送 `split`**、**探头 `A`/`B`**
与**去皮原码 `tare_raw`**；服务启动记录机、副屏两个 ELF 样例进程
（各自 `dlopen` 同一款原插件并去皮），随后**分批送入原码**，
**点号从 1 起跨批连续**，力值全部由进程内的原插件换算，
每笔都带从实际函数地址实测的 `function_build_id`。

- **共读 shared**：两端从**同一条管道**取数，各自 `fstat` 实测管道 inode
  回报（两者相等即为同一管道）；试验员用 `readers` 按点指定由谁读。
  例：A 用原码 4 去皮后送入 7、19、10，副屏只读第 2 点 → 副屏力值 30，
  记录机读到 6、12，峰值 12。
- **分送 split**：服务把每点分别送达两端。记录机**不等副屏**，按序收齐
  每批力值（进程内自校验点号连续，**不漏不重**）；副屏正常逐点显示。
  可 `pause_display` 暂停副屏读取（SIGSTOP），也可
  `kill_display_after_read` 在副屏**读到指定点但尚未显示**时强停该进程
  （SIGKILL）。副屏 `resume_display`（SIGCONT）或 `restart_display`
  （全新进程）后，**无须新输入**即补显积压期间**首次达到最大力值的点**
  和**末点**，其余略过；**已读未显示的点也算积压**；显示点号全程严格递增。

### `POST /api/joint/sessions` —— 开启一轮联调

```json
{"mode": "shared", "probe": "A", "tare_raw": 4}
```

响应即会话快照（见下方查询），含两端 `pid` 与实测 `pipe` inode。

### `POST /api/joint/sessions/<id>/batches` —— 分批送入原码

```json
{"raw_codes": [7, 19, 10], "readers": ["recorder", "display", "recorder"]}
```

`readers` 仅共读模式需要（省略时全由记录机读）；分送模式每点两端各收
一份，不接受 `readers`。响应 `points` 给出每点的点号、实读者与力值。

### `POST /api/joint/sessions/<id>/control` —— 分送控制

```json
{"action": "pause_display"}
{"action": "resume_display"}
{"action": "kill_display_after_read", "point": 9}
{"action": "restart_display"}
```

`resume_display` / `restart_display` 的响应 `result.backfilled` 列出本次
补显的点号。

### `GET /api/joint/sessions/<id>` —— 查询两端实测状态

响应节选（分送、副屏暂停中）：

```json
{
  "mode": "split", "probe": "A", "tare_raw": 4, "next_point": 7,
  "recorder": {"pid": 563, "proc_state": "sleeping",
               "read_points": [{"point": 1, "force": 6}, "..."],
               "peak": {"point": 5, "force": 42}},
  "display":  {"pid": 564, "state": "paused", "proc_state": "stopped",
               "generation": 1, "read_points": ["..."],
               "shown_points": [1, 2, 3]},
  "pipe": {"recorder_inode": 184542001, "display_inode": 184542002, "same": false},
  "backlog": {"count": 3, "points": [{"point": 4, "raw": 8, "force": 8}, "..."]}
}
```

`GET /api/joint/sessions` 列出全部会话；`DELETE /api/joint/sessions/<id>`
结束联调并回收两个进程。

## 直接使用 ELF 执行器（不经过服务）

```bash
# 混跑：--lib 顺序即装载顺序
printf 'OP\tA\tconvert\t10\nOP\tB\tconvert\t10\n' \
  | ./bin/probe_worker mixed --lib A:$PWD/lib/libprobe_a.so \
                             --lib B:$PWD/lib/libprobe_b.so

# 隔离：每路一个进程
printf 'OP\tB\tconvert\t10\n' \
  | ./bin/probe_worker isolated --channel B --lib $PWD/lib/libprobe_b.so
```

## 设计说明

- worker 与服务之间用 stdin/stdout 上的 TSV 行协议（`READY`/`RESULT`/`ERROR`），
  无第三方依赖；HTTP API 本身完全使用 JSON；
- 隔离模式下服务按操作顺序把请求交错分发到两个长驻 worker 进程，
  每路库只 `dlopen` 在自己的进程里，符号经本路句柄解析；
- 固定 Build ID 通过链接参数 `-Wl,--build-id=0x…` 写入，
  可用 `readelf -n lib/*.so` 复核；
- 联调侧的记录机/副屏是同一类行协议 ELF 样例：共读时服务把共享管道
  读端 fd 同时交给两个进程（`pass_fds`），按点发 `READ` 指令指定读者；
  分送时服务逐点同步投递，副屏的“已读未显示”窗口由其 `ARM` 调试钩子
  （读到布防点号后、显示前 `raise(SIGSTOP)`）保证，服务随即 SIGKILL 强停；
  积压与补显（首达最大力值点 + 末点）由服务按记录机的完整力值序列计算，
  不依赖副屏进程的内存状态，因此强停重启后无须新输入即可补显。
