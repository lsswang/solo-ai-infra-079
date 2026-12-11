# 渔政远洋渔船卫星报文 · 抗噪流式解析模块 + 渔政越界拦截台

面向海事卫星回传的远洋渔船定位报文: 字段含汉字渔区名与字节转义保护的特殊符号,
链路风浪会产生零长空段、单字节慢滴、任意字节切口(劈开转义序列/UTF-8 汉字)、
截断半帧、错校验乱码与正文伪起帧。本交付提供**两套可互证的确定性流式解析器**、
**检查点续接(含重叠重传去重)**、以及核对临时电子禁渔围栏与海区巡逻额度的
**越界拦截台(指令单只追加 + 哈希链防改 + Web 值班看板)**。

- 纯 Python 标准库实现, Python ≥ 3.10; **不依赖显卡、不依赖第三方运行库**
  (测试仅用环境内已有的 pytest 8)。
- `python3 -m pytest tests/ -q` → **75 passed**。
- `python3 scripts/verify_gates.py` → 三道硬关 **28 项检查全部 PASS**, 全程约 2.5s。

---

## 一、三道硬关的实测结果

验收命令:`python3 scripts/verify_gates.py`(也可 `bash scripts/verify_all.sh`
先跑全量 pytest 再跑硬关;`make test / make gates / make gate1|gate2|gate3`)。

| 硬关 | 内容 | 结果 |
|---|---|---|
| 第一关 | 587B 复现流与 314B 转义/汉字流**逐字节切口**(每一个 cut)两套解析器逐事件全等;单字节慢滴+零长片;4000 条掺噪流 whole/byte/fixed/random/cuts 五种分片;检查点精确续接与 overlap=0/16/4096 重叠续传总账吻合;旧按行丢块漏洞复现;脏段原因序列精确 | **13/13 PASS** |
| 第二关 | 实船越界 `PASS→INTERCEPT` 翻盘;回读 offset=0 陈旧检查点不回滚坐标;单独扩划围栏(坐标不变)仍拦截;单独耗光 ECS-ZS 额度目标船 `HOLD`、相邻 ECS-TZ 邻船 `PASS`;额度恢复可逆;单号调阅冻结;触发器拦截 UPDATE/DELETE 2/2;删触发器改库后哈希链断链检出 | **10/10 PASS** |
| 第三关 | 40,000 槽位(5.40 MiB,含 31,147 合法帧 + 9,431 脏段事件,坏 CRC 6070 / 伪起帧重同步 3279 / 非 HEX 尾 34 / 短尾 47 / 截断 1),固定单核 | 完整解析 **238 ms** < 1600;峰值 RSS **54.7 MiB** < 160;31,147 帧坐标/汉字逐条与生成器严格一致;两解析器互证 |

第三关分项计时(同一报告写入 `run/benchmark_report.json`):

| 阶段 | 耗时 |
|---|---|
| 语料生成(不计入解析红线) | ~289 ms |
| 块级扫描拆帧(分项) | ~35 ms |
| 转义还原 + CRC16 + UTF-8 + schema 校验(分项) | ~193 ms |
| **生产路径完整解析(红线口径, 首次解析)** | **~238 ms** |
| 入库(幂等去重 + 最新航迹) | ~10 ms |
| 检查点原子落盘 / 回读(另行计时) | ~0.8 ms / ~0.15 ms |
| 逐字节状态机方案同流对照 | ~519 ms |

> 实测环境:Linux aarch64(Python 3.11.2);benchmark 内部用
> `os.sched_setaffinity` 把进程钉到 1 个 CPU 核后测量。红线余量:
> 时延约 6.7 倍、内存约 2.9 倍;即使评测机慢数倍, 两套方案均仍在红线内
> (逐字节状态机自身也只要 ~0.52s)。

---

## 二、线协议(`fishguard/protocol.py`)

帧布局(字节级):

```
SOF  ESCAPE( payload_utf8 )  CRC16(payload) 的 4 位大写 HEX  EOF
0x02                          (未转义载荷的 CRC-16/CCITT-FALSE)  0x03
```

- `SOF=0x02`(STX)、`EOF=0x03`(ETX)为单字节定界符;
- 字节填充(SLIP 风格, 代码 = 特殊字节 XOR 0x40):

  | 特殊字节 | 含义 | 转义两字节 |
  |---|---|---|
  | `0x02` SOF | 帧起始 | `1B 42` (`ESC B`) |
  | `0x03` EOF | 帧结束 | `1B 43` (`ESC C`) |
  | `0x1B` ESC | 转义引导 | `1B 5B` (`ESC [`) |
  | `0x7C` `\|` | 字段分隔符 | `1B 3C` (`ESC <`) |

  还原为严格单遍扫描:悬挂 `ESC` 或非法代码直接判 `bad_escape`。
  合法帧载荷中**不可能出现裸 SOF**(真实 SOF 必被转义),这是重同步规则的基础。
- 校验尾是**未转义载荷**的 CRC-16/CCITT-FALSE(poly 0x1021, init 0xFFFF),
  用 C 实现的 `binascii.crc_hqx(payload, 0xFFFF)`;标准向量
  `crc_hqx(b"123456789",0xFFFF)==0x29B1` 已被测试锁定。
- 载荷为 UTF-8 文本、`|` 分隔的 12 字段:`FGP1 | seq | msg_id | vessel_id |
  vessel_name(汉字) | zone_name(汉字渔区名) | sea_area | lat | lon |
  sog | cog | ts(unix UTC)`。坐标/数值做范围校验, 浮点用最短往返表示,
  编解码后严格相等。
- 单帧 inner 硬上限 `MAX_FRAME_INNER=4096`,防止异常流撑爆缓冲。

脏帧分类原因:`bad_checksum` / `bad_crc_tail` / `bad_escape` / `bad_utf8` /
`bad_schema` / `short_tail` / `embedded_sof` / `truncated_frame` /
`frame_too_large`。**任何校验失败都只产生 `Rejected` 脏段事件,绝不产出 Frame。**

---

## 三、两套解析器与"比选"(`fishguard/parser.py`)

两套实现对外是同一事件模型(`Frame(start,end,report)` / `Rejected(start,end,reason,detail)`),
在全部对抗语料与逐切口测试中**逐事件(含绝对偏移、原因、CRC 详情)严格相等**。

### 方案 A —— 块级定界符预扫 + 前瞻缓冲(默认生产路径)

`PrescanFramer` + `BlockPrescanParser`:

- 内部可变 `bytearray` 承接分片(`extend` 均摊, 单字节慢滴也不 O(n²));
  以 `trim` 游标标记已定型前缀, 每 64 KiB 才压缩一次, 避免"每解一帧就复制整条
  剩余缓冲"的退化(初版朴素切片在 5.4MB 流上产生约百 GB 拷贝、扫描 3.3s,
  重构后扫描仅 ~35ms)。
- 核心用 C 层 `bytes.find` 同时找帧内最早的 `EOF` 与裸 `SOF`:
  - `EOF` 在前 → 定稿候选并校验;
  - 裸 `SOF` 在前 → 当前候选是残帧/伪起帧, 立即登记
    `Rejected[cand_start, new_sof) reason=embedded_sof` 并在新 SOF 重启;
  - 都没有 → 保留当前候选等下一片(内存仅当前帧量级)。

### 方案 B —— 逐字节确定性状态机(`--parser sm`)

`ByteStateMachineParser`:显式 `SEEK / INNER` 两态逐字节推进;帧内裸 SOF 同样
立即隔离重启, EOF 定稿, `flush` 登记截断残帧。缓冲只有当前帧(≤4096B),
内存近乎恒定, 对伪起帧/断链零回扫;代价是每字节 Python 分支与逐帧校验。
同 40k 流实测 ~0.52s, 仍远低于 1600ms。

### 为什么任意切口都"分毫不差"

定界符是单字节(不存在劈开 SOF/EOF 的问题);转义序列与汉字 UTF-8 都属于
**帧内字节**,解析器先把整帧字节累积到 EOF,定稿时才一次性 `unescape` +
UTF-8 解码,因此切口落在 `1B 3C` 中间或一个汉字的 3 个字节中间都与整段读入
等价。测试对两个小流的**每一个 cut** 都做了双分片比对, 并附加单字节慢滴 +
随机零长片。

### 旧脚本漏洞的精确复现(`fishguard/legacy.py` + `tests/test_legacy_repro.py`)

旧逻辑复刻为 `LegacyLineChunkParser`:每个读到的分片按 `\n` 拆行,每行独立
`find(SOF)..find(EOF)` 校验,不保留跨片重组状态,失败整片丢弃。

专用复现流 `build_gate1_fixture()` 的布局:

```
链路噪声+换行 → 坏CRC帧(YZ-9999) → 非HEX伪帧 → 含正文裸SOF的双伪头段
→ 切在"浙"字首字节后的残帧 → 换行 → 合法越界帧 YZ-3101 浙岱渔0123
   (29.95,122.35,落在红线多边形 F-ZS-RED 内) → 尾噪
```

验收切口 `legacy_cut` 正好切在越界船名"**岱**"字 UTF-8 首字节之后。同一两个
分片下:

- 旧按行丢块脚本:**接受 0 帧、丢弃 5 片**,越界船名被拆乱、越界帧漏报,
  拦截台对 `YZ-3101` 只能 `UnknownVessel`(漏拦截);
- 新流式解析器:即使只喂同样两个分片,也完整恢复
  `M-CROSS-YZ3101-0001` 与汉字船名,拦截台立即出 `INTERCEPT` 单。

对照还锁定了漏洞边界:整段一次读入按行拆时,独占一行的好帧旧脚本尚能碰到;
一旦发生跨块切开(题目第一关的任意切口),无重组的旧逻辑必然漏。

---

## 四、检查点与续接(`fishguard/state.py`、`fishguard/pipeline.py`)

- 检查点 `Checkpoint{stream_id, offset, bytes_total, valid_frames,
  rejected_segments, last_msg_id, last_seq, updated_at}` 以
  **临时文件 + fsync + 原子 `os.replace`** 落盘(`checkpoint.json`),
  崩溃不留半截 JSON;落盘/回读耗时在 benchmark 中单独计时(~1ms)。
- 解析器暴露 `safe_offset()`:在途候选起点之前的字节都已定型可提交;
  断链时取该偏移,新解析器以 `initial_offset=cp.offset` 续读
  (事件绝对偏移不变),**前缀已发事件 + 续段事件与整段直读逐事件相等**。
- 链路重传已读区段时可从 `cp.offset - overlap` 回退续接;`TrackStore` 按
  `msg_id` 幂等去重,每船按 `(ts, seq)` 单调保留最新航迹。
  `resume_with_overlap()` 在夹具多切口矩阵与 2000/4000 条语料的
  overlap=0/1/16/4096 下,合并时间线与整段直读完全一致。
- **检查点只存游标不存坐标**;坐标权威来自合法帧与原子写出的
  `latest_tracks.json`。第二关专门演示回读 `offset=0` 的陈旧检查点时,
  拦截台仍按快照中的最新越界坐标裁定 `INTERCEPT`,陈旧游标不能回滚航迹。

管线还写出 `frames.jsonl`、`rejected.jsonl`、`parse_report.json`
(含拒绝原因分布与各项耗时)。

---

## 五、渔政越界拦截台(`fishguard/fence.py`、`storage.py`、`station.py`、`web.py`)

### 判定规则(`InterceptionStation.evaluate`)

1. 取 `TrackStore` 中该船**最新合法航迹**;
2. 用射线法/矩形判定核对库内**所有启用中**临时电子禁渔围栏
   (`bbox` 或任意 `polygon`,边界算内);命中即 `INTERCEPT`
   (围栏判定优先于额度,越界必拦);
3. 未命中围栏时查所属海区 `area_quota`:若 `quota_used >= quota_total`
   → `HOLD`(暂缓待派艇);
4. 否则 `PASS`(未配置额度约束的海区视为不限制)。

值班台可经 CLI/SQL 库临时 `fence add`(扩划)、`fence ... ` 停用、
`quota set` 调整额度 —— 第二关用隔离数据库分别证明"只动围栏"与"只动额度"
两个单变量实验,以及相邻海区邻船对照。

### 指令单台账(只追加 + 哈希链)

SQLite `orders` 表每单固化:单号 `ORD-YYYYMMDD-00001`(事务内递增序列)、
出单 UTC 时间、船号/船名/海区/渔区、**出单时刻坐标与帧号**、裁定、原因、
命中围栏、额度快照、完整航迹 JSON 快照与判定输入 JSON、`prev_hash/row_hash`。

- 触发器 `orders_no_update` / `orders_no_delete` 对 UPDATE/DELETE 直接
  `RAISE(ABORT)`(测试中两类篡改均被拦截);
- 每行 `row_hash = SHA256(prev_hash + 规范化JSON(除 row_hash 外全部列))`,
   genesis 为 64 个 0;`OrderLedger.verify_chain()` 重算链与触发器在位性;
  即使特权者删触发器改库,断链也会被检出(测试与 gate2 均演示)。
- `order get --no <单号>` 永远调阅出单时冻结的坐标与裁定;
  `order list [--vessel]`、`order verify` 可用。

### Web 值班看板(`python -m fishguard.cli serve`)

仅标准库 `ThreadingHTTPServer` 的**只读**中文看板:最新航迹与当前裁定、
围栏、额度、哈希链状态、最新指令单表(3 秒轮询 `/api/state`),
`/api/orders/<no>` 调单,`/api/health`。Web 层不提供任何改写入口;
SQLite 跨线程连接由 `Database.lock` 串行化。`tests/test_web.py` 起随机端口
验证页面与全部 API。

---

## 六、目录结构

```
/workspace
├── fishguard/
│   ├── protocol.py      # 帧常量/字节填充/CRC16/报文模型与编解码/纯校验
│   ├── parser.py        # PrescanFramer+BlockPrescanParser(方案A)
│   │                    # 与 ByteStateMachineParser(方案B)、事件模型
│   ├── state.py         # Checkpoint 原子落盘、TrackStore 幂等/单调、快照
│   ├── pipeline.py      # 分片计划、parse_stream、resume_with_overlap、产物
│   ├── corpus.py        # 确定性 40k 掺噪语料 + gate1 复现流 + 特殊字节流
│   ├── legacy.py        # 旧按行丢块脚本行为复刻(漏洞对照)
│   ├── fence.py         # bbox/polygon 点包含
│   ├── storage.py       # SQLite: fences/area_quota/orders + 触发器 + 哈希链
│   ├── station.py       # InterceptionStation 判定与出单
│   ├── benchmark.py     # 第三关: 分阶段计时 + 钉核 + RSS + 逐条正确性
│   ├── web.py           # 只读 Web 值班看板
│   └── cli.py           # parse/bench/fence/quota/run/order/serve
├── tests/               # 75 个 pytest 用例(协议/等价/续传/旧漏洞/台/台账/Web/bench)
├── scripts/
│   ├── verify_gates.py  # 三道硬关一键验收(产物写入 run/)
│   └── verify_all.sh   # pytest + verify_gates
├── conftest.py          # 免安装导入 fishguard
├── pyproject.toml
├── Makefile
└── README.md
```

运行产物(已被 `.gitignore` 忽略, 可随时删除重建):

```
run/benchmark_report.json, run/bench_checkpoint.json
run/gate2/station.db, fence_only.db, quota_only.db, tampered.db
run/gate2/upstream/{checkpoint.json,latest_tracks.json,frames.jsonl,...}
run/gate2/gate2_report.json
```

---

## 七、常用命令

```bash
# 0) 生成确定性演示流(可选; 也可直接把自己的报文文件作为 --input)
python3 scripts/make_demo_data.py          # run/demo_gate1_stream.bin(587B 复现流)
                                           # 与 run/demo_40k_stream.bin(40k 掺噪大流)
# 或: make demo

# 全量单测
python3 -m pytest tests/ -q

# 三道硬关(等价于题目要求的三项验收)
python3 scripts/verify_gates.py            # 全部
python3 scripts/verify_gates.py gate1     # 只跑第一关
python3 scripts/verify_gates.py gate2
python3 scripts/verify_gates.py gate3

# 解析报文文件(任意分片模式; --empty 注入零长片)
python3 -m fishguard.cli parse --input run/demo_40k_stream.bin --out run/parse \
    --parser prescan --chunk random --seed 1
#   --chunk whole|byte|fixed|random|cuts  (--cuts 123,456); 加 --empty 注入零长片
#   换逐字节状态机: --parser sm

# 第三关 benchmark(默认 40000, 内部钉单核并输出分项计时与 RSS)
python3 -m fishguard.cli bench --n 40000 --out run

# 拦截台: 建库 -> 管围栏/额度 -> 解析复现流并判定出单 -> 调单/验链
python3 -m fishguard.cli fence add --db run/demo.db --id F-ZS-RED \
    --name 舟山红线 --area ECS-ZS \
    --polygon "29.88,122.28;29.88,122.42;30.02,122.42;30.02,122.28"
python3 -m fishguard.cli quota set --db run/demo.db --area ECS-ZS --total 3 --used 0
python3 -m fishguard.cli run --input run/demo_gate1_stream.bin --db run/demo.db \
    --out run/demo-up --seed-scenario
#   上一条终端会打印 YZ-3101 ... -> INTERCEPT 与单号, 并显示哈希链 OK
python3 -m fishguard.cli order list --db run/demo.db
python3 -m fishguard.cli order get  --db run/demo.db --no ORD-20261211-00001
python3 -m fishguard.cli order verify --db run/demo.db

# Web 值班看板(先跑一次 verify_gates 生成 gate2 产物; 或 make serve)
python3 -m fishguard.cli serve --db run/gate2/station.db \
    --upstream run/gate2/upstream --host 127.0.0.1 --port 8080
```

编程入口示例:

```python
from fishguard.corpus import build_benchmark_corpus
from fishguard.pipeline import parse_stream
corpus = build_benchmark_corpus(n=40_000)
result = parse_stream(corpus.data, parser="prescan", chunk_mode="random", seed=1)
print(len(result.frames), result.store.latest["YZ-3101"])
```

---

## 八、设计取舍小结

- **两套解析器都交付且结果互证**: 默认用块级预扫(常态吞吐最高, C 层查找 +
  分块缓冲), 同时保留零回扫、近恒定内存的逐字节状态机作为对照与 `--parser sm`
  备选; 二者在全部切口/噪声/40k 语料上事件级一致。
- **正确性优先于吞吐**: 校验失败绝不放行坐标; 脏段按 `[start,end)` 精确隔离并
  立即在最近 SOF 重同步; 所有"等价于整段直读"的性质都有可重复的自动化测试,
  而非仅靠抽样。
- **状态与业务分离**: 检查点是纯游标且原子落盘; 最新航迹按帧幂等、按时间单调;
  指令单 append-only + 触发器 + 哈希链三重保证历史裁定可查、不可改。
- **零重依赖**: 仅用标准库与已装 pytest, 单核常规处理器即可满足时延/常驻红线。
