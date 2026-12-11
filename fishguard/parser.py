"""抗噪流式帧解析器(两套可互证的实现)。

核心同步规则(两种实现语义严格一致, 且与"整段一次读入"逐事件相同):

1. 在 ``SEARCH`` 态寻找裸 ``SOF=0x02``; SOF 是单字节定界符, 不存在跨片
   劈开定界符的问题; 汉字 UTF-8 与转义序列都是帧内字节, 整帧缓冲到
   EOF 后再统一还原, 故任意字节切口都不影响结果。
2. 帧内(``INNER`` 态)只允许出现"已转义"的特殊字节, 合法编码下裸 SOF
   不可能出现。一旦在帧内再次读到裸 SOF, 说明当前候选是被风浪截断的
   半帧或正文里的伪起帧: 立刻把 ``[候选起点, 新SOF)`` 登记为隔离脏段
   (``embedded_sof``), 并在新 SOF 上重启候选 —— 既不校验放行旧段,
   也不会吞掉紧随其后的合法帧。
3. 读到 EOF 才定稿: CRC 尾 / 转义 / UTF-8 / 字段 schema 任一失败,
   只产出 :class:`Rejected` 脏段事件, 绝不产出 :class:`Frame`。
4. 流结束仍未等到 EOF 的在途候选, 由 ``flush`` 登记为
   ``truncated_frame`` 脏段。

实现 A :class:`PrescanFramer` + :class:`BlockPrescanParser`
    块级定界符快速预扫, ``bytes.find`` 在 C 层完成, 常态吞吐最高;
    带前瞻缓冲(只保留当前候选), 遇到密集伪起帧会逐段回退重启。

实现 B :class:`ByteStateMachineParser`
    逐字节确定性状态机, 缓冲仅为"当前帧"(协议上限 4096 字节),
    与流长度无关, 抗伪起帧/断链零回扫, 代价是每字节 Python 分支。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .protocol import (
    EOF,
    EOF_BYTES,
    MAX_FRAME_INNER,
    SOF,
    SOF_BYTES,
    TrackReport,
    verify_inner,
)

#: 解析事件: 合法帧
@dataclass(frozen=True, slots=True)
class Frame:
    start: int          # 帧首 SOF 的绝对字节偏移(含)
    end: int            # 帧尾 EOF 之后的绝对偏移(不含)
    report: TrackReport

    @property
    def msg_id(self) -> str:
        return self.report.msg_id

    def key(self) -> tuple:
        """用于逐事件比对的规范化键。"""
        r = self.report
        return (
            self.start,
            self.end,
            r.seq,
            r.msg_id,
            r.vessel_id,
            r.vessel_name,
            r.zone_name,
            r.sea_area,
            r.lat,
            r.lon,
            r.sog,
            r.cog,
            r.ts,
        )


#: 解析事件: 被隔离剔除的脏段(不会向后级放行任何坐标)
@dataclass(frozen=True, slots=True)
class Rejected:
    start: int
    end: int
    reason: str
    detail: str = ""

    def key(self) -> tuple:
        return (self.start, self.end, self.reason, self.detail)


Event = Frame | Rejected


@dataclass(frozen=True, slots=True)
class Span:
    """预扫器切出的原始跨度(尚未做转义/CRC 校验)。"""

    kind: str            # 'frame' = SOF..EOF 完整候选; 'dirty' = 被隔离段
    start: int
    end: int
    inner: bytes | None = None
    reason: str | None = None
    detail: str = ""


class _Base:
    initial_offset: int = 0

    # -- 供检查点使用的安全提交偏移 -------------------------------------
    def safe_offset(self) -> int:  # pragma: no cover - 抽象
        raise NotImplementedError

    def bytes_seen(self) -> int:  # pragma: no cover - 抽象
        raise NotImplementedError


class PrescanFramer(_Base):
    """块级预扫 + 前瞻缓冲的**原始跨度**切分器(不做业务校验)。

    增量 ``feed`` 与整段 ``feed(data)+flush()`` 产出的 :class:`Span`
    序列严格一致; 偏移均为相对整条连续流的绝对偏移(可通过
    ``initial_offset`` 从检查点续接)。

    缓冲管理: 内部用可变 ``bytearray`` 承接分片(单字节慢滴也均摊),
    以 ``trim`` 游标标记已定型前缀, 仅当已消费前缀超过
    ``COMPACT_BYTES`` 时才一次性 ``del buf[:trim]`` 压缩, 避免"每解一帧
    就切片复制整条剩余缓冲"的 O(n²) 退化。
    """

    COMPACT_BYTES = 65_536

    def __init__(self, initial_offset: int = 0, max_inner: int = MAX_FRAME_INNER):
        self.buf = bytearray()
        self.base = initial_offset      # buf[0] 的绝对偏移
        self.trim = 0                   # buf 中已逻辑消费前缀的长度
        self.max_inner = max_inner
        self._in_frame = False
        self.cand_start = -1            # 在途候选 SOF 的绝对偏移
        self.cand_idx = -1              # 在途候选 SOF 在 buf 中的下标
        self.noise_bytes = 0
        self.span_count = 0

    def bytes_seen(self) -> int:
        return self.base + len(self.buf)

    def safe_offset(self) -> int:
        # 在途候选起点之前都已定型可提交; 候选本身可能随续片改变
        return self.cand_start if self._in_frame else self.base + self.trim

    def _compact(self) -> None:
        if self.trim >= self.COMPACT_BYTES:
            t = self.trim
            del self.buf[:t]
            self.base += t
            self.trim = 0
            if self._in_frame:
                self.cand_idx -= t

    def _drop_all(self) -> None:
        self.base += len(self.buf)
        self.buf.clear()
        self.trim = 0

    def feed(self, chunk: bytes) -> list[Span]:
        if not chunk:
            return []
        self.buf.extend(chunk)
        out: list[Span] = []
        while True:
            if not self._in_frame:
                i = self.buf.find(SOF_BYTES, self.trim)
                if i < 0:
                    # 剩余缓冲全是无定界符噪声; SOF 是单字节, 无需保留
                    self.noise_bytes += len(self.buf) - self.trim
                    self._drop_all()
                    break
                if i > self.trim:
                    self.noise_bytes += i - self.trim
                self.trim = i
                self._in_frame = True
                self.cand_idx = i
                self.cand_start = self.base + i
            # 帧内: 找最早的 EOF 与裸 SOF(均在候选 SOF 之后)
            e = self.buf.find(EOF_BYTES, self.cand_idx + 1)
            s = self.buf.find(SOF_BYTES, self.cand_idx + 1)
            if s != -1 and (e == -1 or s < e):
                # 伪起帧 / 残帧后的新起始: 隔离旧候选, 在新 SOF 重启
                out.append(
                    Span(
                        kind="dirty",
                        start=self.cand_start,
                        end=self.base + s,
                        reason="embedded_sof",
                        detail="raw SOF inside candidate; resync at new SOF",
                    )
                )
                self.span_count += 1
                self.cand_idx = s
                self.cand_start = self.base + s
                self.trim = s
                self._compact()
                continue
            if e != -1:
                inner = bytes(self.buf[self.cand_idx + 1:e])
                end = self.base + e + 1
                if len(inner) > self.max_inner:
                    out.append(
                        Span("dirty", self.cand_start, end,
                             reason="frame_too_large",
                             detail=f"inner {len(inner)} > {self.max_inner}")
                    )
                else:
                    out.append(Span("frame", self.cand_start, end, inner=inner))
                self.span_count += 1
                self.trim = e + 1
                self._in_frame = False
                self.cand_start = -1
                self.cand_idx = -1
                self._compact()
                continue
            # 两个标记都没出现
            if len(self.buf) - self.cand_idx - 1 > self.max_inner:
                end = self.base + len(self.buf)
                out.append(
                    Span("dirty", self.cand_start, end,
                         reason="frame_too_large",
                         detail=f"pending inner > {self.max_inner} without EOF/SOF")
                )
                self.span_count += 1
                self._in_frame = False
                self.cand_start = -1
                self.cand_idx = -1
                self._drop_all()
                break
            # 数据不足, 等下一片(先压缩已定型前缀, 保持缓冲近恒定)
            self._compact()
            break
        return out

    def flush(self) -> list[Span]:
        out: list[Span] = []
        if self._in_frame and self.cand_idx >= 0:
            end = self.base + len(self.buf)
            out.append(
                Span("dirty", self.cand_start, end,
                     reason="truncated_frame",
                     detail="stream ended before EOF")
            )
            self.span_count += 1
            self._drop_all()
            self._in_frame = False
            self.cand_start = -1
            self.cand_idx = -1
        elif not self._in_frame and self.trim < len(self.buf):
            # 残余无 SOF 噪声
            self.noise_bytes += len(self.buf) - self.trim
            self._drop_all()
        return out


class BlockPrescanParser(_Base):
    """方案 A: 预扫切 span + 逐候选校验, 输出业务事件。"""

    name = "block_prescan"

    def __init__(self, initial_offset: int = 0, max_inner: int = MAX_FRAME_INNER):
        self.framer = PrescanFramer(initial_offset=initial_offset, max_inner=max_inner)
        self.accepted = 0
        self.rejected = 0

    @property
    def base(self) -> int:
        return self.framer.base

    def bytes_seen(self) -> int:
        return self.framer.bytes_seen()

    def safe_offset(self) -> int:
        return self.framer.safe_offset()

    def feed(self, chunk: bytes) -> list[Event]:
        events: list[Event] = []
        for span in self.framer.feed(chunk):
            events.extend(self._convert(span))
        return events

    def flush(self) -> list[Event]:
        events: list[Event] = []
        for span in self.framer.flush():
            events.extend(self._convert(span))
        return events

    def _convert(self, span: Span) -> list[Event]:
        if span.kind == "dirty":
            self.rejected += 1
            return [Rejected(span.start, span.end, span.reason or "dirty", span.detail)]
        report, reason, detail = verify_inner(span.inner or b"", span.start, span.end)
        if report is None:
            self.rejected += 1
            return [Rejected(span.start, span.end, reason or "bad_frame", detail)]
        self.accepted += 1
        return [Frame(span.start, span.end, report)]


class ByteStateMachineParser(_Base):
    """方案 B: 逐字节确定性状态机(内存近恒定, 零回扫)。

    状态: ``SEEK`` 寻找起始 SOF; ``INNER`` 累积帧内字节并在裸 SOF 处
    立即重同步、在 EOF 处定稿。转义/UTF-8 的跨片状态不需要显式保存 ——
    帧内字节先整体入缓冲, 定稿时才一次性还原, 因此任意切口(包括把
    ``ESC <code>`` 两字节或一个汉字的 3 个 UTF-8 字节切开)都等价。
    """

    name = "byte_sm"
    SEEK = 0
    INNER = 1

    def __init__(self, initial_offset: int = 0, max_inner: int = MAX_FRAME_INNER):
        self.offset = initial_offset   # 已消费字节数(绝对)
        self.state = self.SEEK
        self.cand_start = -1
        self._inner = bytearray()
        self.max_inner = max_inner
        self.accepted = 0
        self.rejected = 0
        self.noise_bytes = 0

    def bytes_seen(self) -> int:
        return self.offset

    def safe_offset(self) -> int:
        return self.cand_start if self.state == self.INNER else self.offset

    def feed(self, chunk: bytes) -> list[Event]:
        if not chunk:
            return []
        out: list[Event] = []
        for b in chunk:
            self.offset += 1
            pos = self.offset - 1  # 当前字节绝对偏移
            if self.state == self.SEEK:
                if b == SOF:
                    self.state = self.INNER
                    self.cand_start = pos
                    self._inner = bytearray()
                else:
                    self.noise_bytes += 1
                continue
            # INNER
            if b == SOF:
                # 帧内裸 SOF: 隔离旧候选, 在本字节重启
                out.append(
                    Rejected(self.cand_start, pos, "embedded_sof",
                             "raw SOF inside candidate; resync at new SOF")
                )
                self.rejected += 1
                self.cand_start = pos
                self._inner = bytearray()
                continue
            if b == EOF:
                end = pos + 1
                start = self.cand_start
                inner = bytes(self._inner)
                self._inner = bytearray()
                self.state = self.SEEK
                self.cand_start = -1
                if len(inner) > self.max_inner:
                    out.append(Rejected(start, end, "frame_too_large",
                                        f"inner {len(inner)} > {self.max_inner}"))
                    self.rejected += 1
                else:
                    report, reason, detail = verify_inner(inner, start, end)
                    if report is None:
                        out.append(Rejected(start, end, reason or "bad_frame", detail))
                        self.rejected += 1
                    else:
                        out.append(Frame(start, end, report))
                        self.accepted += 1
                continue
            self._inner.append(b)
            if len(self._inner) > self.max_inner:
                # 超长候选: 在当前字节处隔离, 回到 SEEK 找下一个 SOF
                end = pos + 1
                out.append(Rejected(self.cand_start, end, "frame_too_large",
                                     f"pending inner > {self.max_inner}"))
                self.rejected += 1
                self._inner = bytearray()
                self.state = self.SEEK
                self.cand_start = -1
        return out

    def flush(self) -> list[Event]:
        out: list[Event] = []
        if self.state == self.INNER:
            end = self.offset
            out.append(Rejected(self.cand_start, end, "truncated_frame",
                                 "stream ended before EOF"))
            self.rejected += 1
            self._inner = bytearray()
            self.state = self.SEEK
            self.cand_start = -1
        return out


def parse_all(data: bytes, parser_cls=BlockPrescanParser, **kw) -> list[Event]:
    """整段一次读入并解析(等价性基准)。"""
    p = parser_cls(**kw)
    events = p.feed(data)
    events.extend(p.flush())
    return events


def accepted_frames(events: list[Event]) -> list[Frame]:
    return [e for e in events if isinstance(e, Frame)]


def rejected_segments(events: list[Event]) -> list[Rejected]:
    return [e for e in events if isinstance(e, Rejected)]


def events_equal(a: list[Event], b: list[Event]) -> bool:
    """逐事件(含偏移/原因/详情)严格相等比较。"""
    if len(a) != len(b):
        return False
    for x, y in zip(a, b):
        if type(x) is not type(y):
            return False
        if isinstance(x, Frame):
            if x.key() != y.key():
                return False
        elif x.key() != y.key():
            return False
    return True
