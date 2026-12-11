"""旧版脚本行为复刻: 按换行/读到的分片拆片, 片内独立找帧校验, 失败整片丢弃。

这是三道硬关第一关要求"重现漏洞"的对照实现。它**没有**跨分片重组缓冲,
因此当一帧被链路在任意字节处切开(尤其切在汉字 UTF-8 或转义序列中间)
时, 两个分片各自都凑不成完整帧, 越界实船报文会被当成报错块整体漏掉;
若坏帧与好帧同处一个按行切出的大块, 整块丢弃还会连累紧随其后的正常
回传。新解析器的流式状态机/预扫器不存在此问题。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .protocol import EOF_BYTES, SOF_BYTES, TrackReport, verify_inner


@dataclass
class LegacyResult:
    accepted: list[TrackReport] = field(default_factory=list)
    accepted_ids: list[str] = field(default_factory=list)
    dropped_pieces: int = 0
    empty_pieces: int = 0

    @property
    def count(self) -> int:
        return len(self.accepted)


class LegacyLineChunkParser:
    """逐分片喂入的旧脚本(分片之间不保留任何重组状态)。"""

    def __init__(self) -> None:
        self.result = LegacyResult()

    def feed(self, chunk: bytes) -> None:
        # 旧脚本: 先按换行拆片, 每一片独立处理; 不缓存跨片残段
        for line in chunk.split(b"\n"):
            self._process_line(line)

    def _process_line(self, line: bytes) -> None:
        if not line.strip():
            self.result.empty_pieces += 1
            return
        i = line.find(SOF_BYTES)
        if i < 0:
            self.result.dropped_pieces += 1
            return
        j = line.find(EOF_BYTES, i + 1)
        if j < 0:
            # 半帧: 旧脚本直接把本片当报错段丢弃
            self.result.dropped_pieces += 1
            return
        inner = line[i + 1:j]
        report, reason, _detail = verify_inner(inner, i, j + 1)
        if report is None:
            # 校验失配/伪头/乱码: 整块丢弃(且不继续在片内找下一帧)
            self.result.dropped_pieces += 1
            return
        self.result.accepted.append(report)
        self.result.accepted_ids.append(report.msg_id)

    def finish(self) -> LegacyResult:
        return self.result


def legacy_parse_chunks(chunks: list[bytes]) -> LegacyResult:
    """用旧逻辑处理一串任意切分的分片。"""
    p = LegacyLineChunkParser()
    for ch in chunks:
        p.feed(ch)
    return p.finish()


def legacy_parse_whole_lines(data: bytes) -> LegacyResult:
    """旧脚本的"整段读入后按换行拆行"变体(对照用)。"""
    return legacy_parse_chunks([data])
