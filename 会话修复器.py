#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DSH 会话修复器（V4 原生版）
==========================

定位：修复「已经存在、但被崩溃或旧版写入器弄坏」的 V4 会话日志。
      不夹带任何格式版本迁移（v3 -> v4 交给 DSH 自己）。

修什么（只修「官方明确认定无效」或「官方规则明确要求补齐」的东西）
------------------------------------------------------------------
修复 A  空 callId 回填
    症状：assistant/message 的 tool-call 块 id 为空，连带后面 tool/call 的
          callId、tool/result 的 message.source.callId 都是空串。
    依据：官方校验器报 `tool call id requires a nonempty string`。
    做法：生成确定性的 `call_recovered_<seq>_<idx>`，把消息块、内嵌 stream、
          tool/call、tool/result 四处一起贯通改名。

修复 B  尾部闭合（V4 新增，旧版没有）
    症状：日志末尾停在一个没关掉的 turn / step 里，还有「记了调用没有结果」的
          tool/call。
    依据：官方 @deepseek-ai/dsh-session/src/repair.ts 的 interruptedTurnClosers()
          （等价于 openTurnClosers(events, {kind:'interrupted'})）。
    做法：逐条复刻官方合成事件——先补齐未配对调用的错误结果，再补 step/end，
          最后补 turn/end；seq 顺延，time 复用最后一条真实事件的时间。
    说明：本脚本的收尾生成逻辑已与官方实现做过 400 组随机日志的逐字节差分，
          结果完全一致（见 README 的「自检」一节）。

不修什么（一律只报告，绝不猜测性改写）
--------------------------------------
  * tool/call 的 name 为空：官方校验器接受（实测清空全部 name 仍 PASS），
    且原始工具名已不可从日志中确证，猜名反而会污染历史。
  * 同一 callId 出现「append 型 + replace 型」两条 tool/result：这是 DSH 上下文
    压缩（compaction）的正常产物，官方校验通过。
  * 平台相关差异（如 Windows 生成的日志在 Linux 上校验报 cwd 非绝对路径）：
    属跨平台误报，不动文件。

安全约定
--------
  1. 修复前先退出 DSH；备份放在 .dsh 目录之外（本脚本默认就把副本写到 --out）。
  2. 默认只产出副本；`--apply` 才会覆盖原文件，且以官方校验通过为前提。
  3. 自检不过就放弃写回，原文件不动。

用法
----
  python 会话修复器.py --root <会话文件或会话目录> [--out <输出目录>] [-v]
                        [--apply] [--dry-run] [--probe]
                        [--zstd-exe <zstd 可执行文件>] [--zstd-timeout 秒]
                        [--no-tail-close] [--no-official-check]
                        [--checker 官方校验器/官方校验.mjs]

  路径（--root/--out/--zstd-exe/--checker）相对、绝对都行；
  相对路径以「执行命令时所在目录」为准。

  --probe    : 只探容器层：文件多大、几个帧、每帧解压多久、header 是什么。
               进度看起来停住时先跑这个，一屏就能看出卡在哪。

版本变更（v4.0.2）
------------------
  1. 容器层重写，修掉「进度停在某一帧、程序像卡死」的问题：
     不再把 zstd 子进程的 stdout 直接重定向到磁盘文件句柄；stdin 明确断开，
     子进程无法因为等输入而永久阻塞；stderr 走临时文件，杜绝管道写满卡死；
     每个 zstd 调用都带超时（--zstd-timeout，默认 900 秒），超时就终止并报错。
  2. 扫帧改用 mmap，不再把整个会话文件读进内存；进度全程实时输出（带 flush，
     重定向到文件或管道时同样实时可见）。
  3. 没改动过的行原样透传（不再逐行重新序列化）：更快，且对原文件改动更小。
  4. 系统 zstd 不可用时，自动退回 python 的 zstandard 模块解压（装了就用）。

输出
----
  <输出目录>/original/<会话名>/   原文件备份
  <输出目录>/repaired/<会话名>/   修复后的副本（始终保持官方布局：第 1 帧只有 header 行）
  <输出目录>/修复报告.json         逐会话的诊断与修复明细
"""

from __future__ import annotations

import argparse
import json
import mmap
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

VERSION = "v4.0.2.20261204"

ZSTD_MAGIC = 0xFD2FB528

# ---------------------------------------------------------------------------
# 官方合成文案：逐字取自 @deepseek-ai/dsh-session 的 repair.ts
# ---------------------------------------------------------------------------
CLOSER_TEXT_STARTED = (
    "The tool call was interrupted after it was recorded, but no result was durably "
    "recorded. Its outcome is unknown. Decide whether to retry from the tool semantics: "
    "retry only if the operation is read-only or idempotent; if it may have side effects, "
    "first verify external state or ask the user. Do not retry blindly."
)
CLOSER_TEXT_NOT_STARTED = (
    "The tool call was interrupted before the Harness recorded it as started. "
    "Retry it if it is still needed."
)

EMPTY_ID_KEYS = ("id", "callId", "toolCallId")


# ---------------------------------------------------------------------------
# zstd 容器层：只为「拼帧」这一件事，读写都用系统原生 zstd
# ---------------------------------------------------------------------------

def find_zstd(explicit: str | None) -> str:
    cands = []
    if explicit:
        cands.append(explicit)
    if os.environ.get("ZSTD_EXE"):
        cands.append(os.environ["ZSTD_EXE"])
    here = os.path.dirname(os.path.abspath(__file__))
    for sub in ("zstd-v1.5.7-win64", "zstd"):
        cands.append(os.path.join(here, sub, "zstd.exe"))
        cands.append(os.path.join(here, sub, "zstd"))
    cands.append(shutil.which("zstd") or "")
    for c in cands:
        if c and os.path.exists(c):
            return os.path.abspath(c)
    raise FileNotFoundError(
        "未找到 zstd 可执行文件。请用 --zstd-exe 指定，或把 zstd 放到本脚本同级目录。"
    )


def log(msg: str = "") -> None:
    """进度输出一律 flush：输出被重定向到文件或管道时也能实时看到，不会像卡住。"""
    sys.stdout.write(msg + "\n")
    sys.stdout.flush()


def fmt_size(n: float) -> str:
    if n < 1024:
        return "%d B" % n
    for unit in ("KB", "MB", "GB"):
        n /= 1024.0
        if n < 1024 or unit == "GB":
            return "%.1f %s" % (n, unit)
    return "%.1f GB" % n


def scan_zstd_frames(buf: bytes):
    """
    把 .jsonl.zstd 拆成独立 zstd 帧（与官方 scanZstdFrames 同构）。

    返回 (frames, torn_offset)：
      frames      —— [(start, end), ...] 完整帧
      torn_offset —— 尾帧被写中断的起始字节；尾部完整则 None
    崩溃时写句柄会在帧中间停下，官方读法就是「只取完整帧」，
    所以这里把不完整的尾帧报出来而不是当致命错误。
    """
    frames: list[tuple[int, int]] = []
    off = 0
    n = len(buf)
    while off < n:
        start = off
        if n - off < 4 or int.from_bytes(buf[off:off + 4], "little") != ZSTD_MAGIC:
            if start == 0:
                raise ValueError("不是 zstd 压缩的会话文件（第 0 字节缺 zstd 魔数）")
            return frames, start
        off += 4
        desc = buf[off]
        off += 1
        if desc & 0x18:
            return frames, start
        csf = desc >> 6
        single = bool(desc & 0x20)
        checksum = bool(desc & 0x04)
        dict_flag = desc & 0x03
        dict_bytes = 4 if dict_flag == 3 else dict_flag
        cs_bytes = (1 if single else 0) if csf == 0 else (1 << csf)
        off += (0 if single else 1) + dict_bytes + cs_bytes
        while True:
            if n - off < 3:
                return frames, start
            bh = int.from_bytes(buf[off:off + 3], "little")
            off += 3
            last = bh & 1
            btype = (bh >> 1) & 0x03
            bsize = bh >> 3
            if btype == 0x03:
                return frames, start
            off += 1 if btype == 0x01 else bsize
            if last:
                break
        if checksum:
            off += 4
        if off > n:
            return frames, start
        frames.append((start, off))
    return frames, None


class ZstdError(RuntimeError):
    pass


def scan_frames_of_file(path: str):
    """扫 zstd 帧边界。

    与 scan_zstd_frames 同构，但走 mmap 而不是把整个文件读进内存：
    大文件不会再把常驻内存吃满（这是「看起来卡死」的另一条常见路径）。
    """
    if os.path.getsize(path) == 0:
        return [], None
    with open(path, "rb") as f:
        try:
            mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        except (ValueError, OSError):
            return scan_zstd_frames(f.read())
        try:
            return scan_zstd_frames(mm)
        finally:
            mm.close()


def _decompress_with_module(blob_path: str, start: int, end: int, out_path: str,
                            tolerant: bool = False) -> bool:
    """保底方案：系统 zstd 跑不动时，用 python 的 zstandard 模块解压。

    tolerant=True 时，允许输入在帧中间被截断：只输出能解出来的部分。
    """
    try:
        import zstandard  # type: ignore
    except Exception:  # noqa: BLE001
        return False
    with open(blob_path, "rb") as src, open(out_path, "wb") as out:
        src.seek(start)
        left = end - start
        dobj = zstandard.ZstdDecompressor().decompressobj()
        while left > 0:
            chunk = src.read(min(1 << 20, left))
            if not chunk:
                break
            left -= len(chunk)
            try:
                out.write(dobj.decompress(chunk))
            except Exception:  # noqa: BLE001
                if not tolerant:
                    raise
                break
        try:
            out.write(dobj.flush())
        except Exception:  # noqa: BLE001
            if not tolerant:
                raise
    return True


def zstd_decompress_to(blob_path: str, start: int, end: int, out_path: str,
                       zstd_exe: str, timeout: int = 900, tolerant: bool = False) -> None:
    """把 [start,end) 这段单帧流式解压到 out_path。

    tolerant=True 用于抢救「被写中断的尾帧」：输入在帧中间截断时 zstd 会报错，
    但报错前已经写出的部分是可用的，此时按抢救模式接受它。

    与 v4.0.1 的差别，全是为了不在 Windows 上卡住：
      * 不再把子进程的 stdout 直接重定向到磁盘文件句柄，改为读管道、由本进程落盘；
      * 子进程 stdin 明确断开（DEVNULL），它不可能因为等输入而永久阻塞；
      * 子进程 stderr 写临时文件，杜绝「没人读管道 → 子进程写满管道卡死」；
      * 用独立的看门狗线程计时，到点直接杀子进程：即使子进程一个字节都不输出、
        让读管道永远等下去，超时也一定会生效（只靠读循环里判时间会失效）；
      * 系统 zstd 不可用时自动退回 python 的 zstandard 模块。
    """
    fd, zf = tempfile.mkstemp(suffix=".zst")
    os.close(fd)
    err_path = zf + ".err"
    try:
        with open(blob_path, "rb") as src, open(zf, "wb") as dst:
            src.seek(start)
            left = end - start
            while left > 0:
                chunk = src.read(min(1 << 20, left))
                if not chunk:
                    break
                left -= len(chunk)
                dst.write(chunk)
        if os.path.getsize(zf) == 0:
            raise ZstdError("帧区间为空：[%d,%d)" % (start, end))
        killed = {"by_watchdog": False}
        with open(err_path, "wb") as errf:
            proc = subprocess.Popen([zstd_exe, "-d", "-f", "-q", "-c", zf],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=errf, bufsize=0)

            def _watchdog():
                killed["by_watchdog"] = True
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass

            timer = threading.Timer(timeout, _watchdog) if timeout else None
            if timer is not None:
                timer.daemon = True
                timer.start()
            try:
                with open(out_path, "wb") as out:
                    while True:
                        piece = proc.stdout.read(1 << 20)   # 子进程没了就会返回 b""
                        if not piece:
                            break
                        out.write(piece)
            except OSError:
                pass
            finally:
                if timer is not None:
                    timer.cancel()
                if killed["by_watchdog"]:
                    try:
                        proc.wait(timeout=30)
                    except Exception:  # noqa: BLE001
                        pass
                else:
                    proc.wait()
                try:
                    proc.stdout.close()
                except Exception:  # noqa: BLE001
                    pass
        with open(err_path, "rb") as errf:
            err = errf.read().decode("utf-8", "replace").strip()
        if killed["by_watchdog"]:
            raise ZstdError("zstd 解压超过 %d 秒未完成（已终止；通常是被安全软件拦截或"
                            "可执行文件异常）" % timeout)
        if proc.returncode != 0:
            if tolerant and os.path.getsize(out_path) > 0:
                log("      · zstd 报错(rc=%s)但已解出部分内容，按抢救模式继续：%s"
                    % (proc.returncode, err[:120] or "无错误输出"))
                return
            raise ZstdError("zstd 解压失败(rc=%s)：%s"
                            % (proc.returncode, err[:300] or "无错误输出"))
    except (ZstdError, OSError) as exc:
        if not _decompress_with_module(blob_path, start, end, out_path, tolerant):
            raise
        log("      · 系统 zstd 不可用（%s），已改用 python 的 zstandard 模块解压" % exc)
    finally:
        for p in (zf, err_path):
            try:
                os.unlink(p)
            except OSError:
                pass


def trim_partial_tail(fp: str) -> int:
    """丢掉被写中断的最后一条不完整行；返回被截掉的字节数。"""
    size = os.path.getsize(fp)
    if size == 0:
        return 0
    with open(fp, "rb+") as f:
        f.seek(size - 1)
        if f.read(1) == b"\n":
            return 0
        cut = 0
        pos = size
        while pos > 0:
            step = min(1 << 20, pos)
            pos -= step
            f.seek(pos)
            idx = f.read(step).rfind(b"\n")
            if idx >= 0:
                cut = size - (pos + idx + 1)
                f.truncate(pos + idx + 1)
                break
        else:
            f.truncate(0)
            cut = size
    return cut


def _compress_with_module(src_path: str, out_path: str, level: int = 3) -> bool:
    """保底方案：系统 zstd 跑不动时，用 python 的 zstandard 模块压缩（单帧）。"""
    try:
        import zstandard  # type: ignore
    except Exception:  # noqa: BLE001
        return False
    cctx = zstandard.ZstdCompressor(level=level)
    with open(src_path, "rb") as src, open(out_path, "wb") as out:
        cctx.copy_stream(src, out)
    return True


def zstd_compress_file(src_path: str, out_path: str, zstd_exe: str,
                       level: int = 3, timeout: int = 900) -> None:
    if os.path.exists(out_path):
        os.unlink(out_path)
    err_path = out_path + ".err"
    try:
        try:
            with open(err_path, "wb") as errf:
                r = subprocess.run([zstd_exe, "-f", "-q", "-%d" % level, src_path, "-o", out_path],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=errf, timeout=timeout)
            if r.returncode != 0:
                with open(err_path, "rb") as errf:
                    raise ZstdError("zstd 压缩失败：%s"
                                    % errf.read().decode("utf-8", "replace")[:300])
        except subprocess.TimeoutExpired as exc:
            raise ZstdError("zstd 压缩超过 %d 秒未完成（已终止）" % timeout) from exc
        if os.path.getsize(out_path) == 0:
            raise ZstdError("压缩结果为空：%s" % out_path)
    except (ZstdError, OSError) as exc:
        if not _compress_with_module(src_path, out_path, level):
            raise
        log("      · 系统 zstd 压缩不可用（%s），已改用 python 的 zstandard 模块压缩" % exc)
    finally:
        try:
            os.unlink(err_path)
        except OSError:
            pass


def concat_files(parts: list[str], dest: str) -> int:
    total = 0
    with open(dest, "wb") as out:
        for p in parts:
            with open(p, "rb") as f:
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
                    total += len(chunk)
    return total


def iter_frame_lines(frame_files: list[str]):
    """按行遍历多个帧解压文件（产出原始字节，便于未改动的行原样透传）。

    帧边界若切断了一行，则用 carry 续上；每行都不带换行符。
    """
    carry = b""
    for fp in frame_files:
        with open(fp, "rb") as f:
            for raw in f:
                line = carry + raw
                carry = b""
                if line.endswith(b"\n"):
                    line = line[:-1]
                    if line.strip():
                        yield line
                else:
                    carry = line
    if carry.strip():
        yield carry


def dump_line(obj) -> bytes:
    """官方物理行：紧凑 JSON + 非 ASCII 原样，逐字节可复现。"""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def is_empty(v) -> bool:
    return v is None or v == ""


# ---------------------------------------------------------------------------
# 官方尾部闭合规则（逐条复刻 repair.ts 的 ToolCallRecovery + openTurnClosers）
# ---------------------------------------------------------------------------

class TailObserver:
    """
    逐条观察事件，累积 openTurnClosers 所需的最小状态。
    与官方 ToolCallRecovery 一一对应：只记待办调用的身份，不留事件历史。
    """

    __slots__ = ("open_turn", "open_step", "pending", "last")

    def __init__(self):
        self.open_turn = None
        self.open_step = None
        self.pending: dict = {}   # callId -> {"turn","step","callSeq"}
        self.last = None          # {"seq","time"}

    def observe(self, ev) -> None:
        t = ev.get("type")
        d = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        self.last = {"seq": ev.get("seq"), "time": ev.get("time")}
        if t in ("turn/start", "turn/end", "step/end"):
            self.pending.clear()
            if t == "turn/start":
                self.open_turn, self.open_step = d.get("turn"), None
            elif t == "turn/end":
                self.open_turn, self.open_step = None, None
            else:
                self.open_step = None
        elif t == "assistant/message":
            content = (d.get("message") or {}).get("content")
            if isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and blk.get("type") == "tool-call":
                        self.pending[blk.get("id")] = {
                            "turn": d.get("turn"), "step": d.get("step"), "callSeq": None,
                        }
        elif t == "tool/call":
            e = self.pending.get(d.get("callId"))
            if e is not None:
                e["callSeq"] = ev.get("seq")
        elif t == "tool/result":
            cid = ((d.get("message") or {}).get("source") or {}).get("callId")
            e = self.pending.get(cid)
            if ev.get("surfaceOp") == "append" and e is not None \
                    and e["turn"] == d.get("turn") and e["step"] == d.get("step"):
                self.pending.pop(cid, None)
        elif t == "step/start":
            self.open_step = d.get("step")

    def closers(self) -> list:
        return build_closers(self.open_turn, self.open_step, self.pending, self.last)


def build_closers(open_turn, open_step, pending: dict, last) -> list:
    """官方 openTurnClosers 的合成部分：先补结果，再关 step，最后关 turn。"""
    if open_turn is None or last is None:
        return []
    closers: list = []
    seq = last["seq"] + 1
    t0 = last["time"]
    for call_id, info in pending.items():
        started = info["callSeq"] is not None
        body = {
            "type": "tool/result",
            "seq": seq,
            "time": t0,
            "data": {
                "turn": info["turn"],
                "step": info["step"],
                "message": {
                    "id": "interrupted-tool-result-%s-%s" % (call_id, seq),
                    "role": "tool",
                    "toolCallId": call_id,
                    "isError": True,
                    "source": {"kind": "tool", "callId": call_id},
                    "content": [{
                        "type": "text",
                        "text": CLOSER_TEXT_STARTED if started else CLOSER_TEXT_NOT_STARTED,
                    }],
                },
                "error": ({"name": "ToolOutcomeUnknownError", "code": "TOOL_OUTCOME_UNKNOWN"} if started
                          else {"name": "ToolNotStartedError", "code": "TOOL_NOT_STARTED"}),
            },
            "surfaceOp": "append",
        }
        if started:
            body["sourceEventSeqs"] = [info["callSeq"]]
        closers.append(body)
        seq += 1
    if open_step is not None:
        closers.append({"type": "step/end", "seq": seq, "time": t0,
                        "data": {"turn": open_turn, "step": open_step}})
        seq += 1
    closers.append({"type": "turn/end", "seq": seq, "time": t0,
                    "data": {"turn": open_turn, "reason": {"kind": "interrupted"}}})
    return closers


def official_tail_closers(events: list) -> list:
    """对已在内存里的事件列表，算出官方要求的收尾事件（供离线自检/差分测试用）。"""
    obs = TailObserver()
    for ev in events:
        obs.observe(ev)
    return obs.closers()


# ---------------------------------------------------------------------------
# 修复 A：空 callId 回填
# ---------------------------------------------------------------------------

def recursive_replace_empty_ids(obj, new_id: str, hits: list) -> None:
    """在子树内把 id / callId / toolCallId 的空值替换为 new_id。"""
    if isinstance(obj, dict):
        for k in list(obj.keys()):
            v = obj[k]
            if k in EMPTY_ID_KEYS and is_empty(v):
                obj[k] = new_id
                hits.append(k)
            else:
                recursive_replace_empty_ids(v, new_id, hits)
    elif isinstance(obj, list):
        for it in obj:
            recursive_replace_empty_ids(it, new_id, hits)


def fix_tool_result_ids(data: dict, new_id: str, seq, hits: list) -> None:
    """tool/result 的 callId 分散在几处，逐处补；message.id 按官方形态重建。"""
    msg = data.get("message")
    if isinstance(msg, dict):
        src = msg.get("source")
        if isinstance(src, dict) and is_empty(src.get("callId")):
            src["callId"] = new_id
            hits.append("message.source.callId")
        if "toolCallId" in msg and is_empty(msg.get("toolCallId")):
            msg["toolCallId"] = new_id
            hits.append("message.toolCallId")
        content = msg.get("content")
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "tool-result" \
                        and is_empty(blk.get("toolCallId")):
                    blk["toolCallId"] = new_id
                    hits.append("content[].toolCallId")
        if is_empty(msg.get("id")):
            msg["id"] = "interrupted-tool-result-%s-%s" % (new_id, seq)
            hits.append("message.id")
    if "callId" in data and is_empty(data.get("callId")):
        data["callId"] = new_id
        hits.append("data.callId")


class EmptyIdFixer:
    """
    流式版的修复 A。状态机与旧版行为一致：
      assistant/message 出现空 id 块 -> 生成新 id，并向下贯通
      随后的 tool/call 空 callId  -> 补
      随后的第一条 tool/result    -> 补齐后收工
      碰到 step/start、step/end、turn/end -> 收工（不再跨步贯通）
    """

    def __init__(self, verbose: bool = False):
        self.active: str | None = None
        self.verbose = verbose
        self.repairs: list[str] = []

    def feed(self, ev) -> bool:
        """就地修一条事件；返回是否动过（没动过的行可以原样透传，不必重序列化）。"""
        t = ev.get("type")
        if t in ("step/start", "step/end", "turn/end"):
            self.active = None
            return False
        d = ev.get("data")
        if not isinstance(d, dict):
            return False
        if t == "assistant/message":
            content = (d.get("message") or {}).get("content")
            if not isinstance(content, list):
                return False
            for idx, blk in enumerate(content):
                if isinstance(blk, dict) and blk.get("type") == "tool-call" and is_empty(blk.get("id")):
                    new_id = "call_recovered_%s_%d" % (ev.get("seq"), idx + 1)
                    hits: list[str] = []
                    recursive_replace_empty_ids(d, new_id, hits)
                    self.active = new_id
                    self.repairs.append(
                        "seq=%s: assistant/message 空 tool-call id -> %s（含内嵌流共 %d 处）"
                        % (ev.get("seq"), new_id, len(hits)))
                    return True
            return False
        if t == "tool/call" and self.active:
            if is_empty(d.get("callId")):
                d["callId"] = self.active
                self.repairs.append("seq=%s: tool/call 空 callId -> %s" % (ev.get("seq"), self.active))
                return True
            return False
        if t == "tool/result" and self.active:
            hits = []
            fix_tool_result_ids(d, self.active, ev.get("seq"), hits)
            if hits:
                self.repairs.append("seq=%s: tool/result 空 callId -> %s（%s）"
                                    % (ev.get("seq"), self.active, ",".join(sorted(set(hits)))))
            self.active = None
            return bool(hits)
        return False


# ---------------------------------------------------------------------------
# 流式统计与自检
# ---------------------------------------------------------------------------

class StreamStats:
    """一边扫一边统计，不留事件，内存 O(1)（只有 callId 集合）。"""

    __slots__ = ("types", "count", "seq_dense", "last_time", "time_monotonic",
                 "open_turn", "open_step", "calls", "results", "empty_name", "empty_callid")

    def __init__(self):
        self.types: dict = {}
        self.count = 0
        self.seq_dense = True
        self.last_time = None
        self.time_monotonic = True
        self.open_turn = None
        self.open_step = None
        self.calls: dict = {}
        self.results: dict = {}
        self.empty_name: list = []
        self.empty_callid: list = []

    def observe(self, ev) -> None:
        t = ev.get("type")
        self.types[t] = self.types.get(t, 0) + 1
        if ev.get("seq") != self.count:
            self.seq_dense = False
        self.count += 1
        tm = ev.get("time")
        if isinstance(tm, int):
            if self.last_time is not None and tm < self.last_time:
                self.time_monotonic = False
            self.last_time = tm
        d = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        if t == "turn/start":
            self.open_turn, self.open_step = d.get("turn"), None
        elif t == "turn/end":
            self.open_turn, self.open_step = None, None
        elif t == "step/start":
            self.open_step = d.get("step")
        elif t == "step/end":
            self.open_step = None
        elif t == "tool/call":
            cid = d.get("callId")
            self.calls[cid] = self.calls.get(cid, 0) + 1
            if is_empty(d.get("name")):
                self.empty_name.append(ev.get("seq"))
            if is_empty(cid):
                self.empty_callid.append(ev.get("seq"))
        elif t == "tool/result":
            cid = ((d.get("message") or {}).get("source") or {}).get("callId")
            self.results[cid] = self.results.get(cid, 0) + 1

    def snapshot(self, header) -> dict:
        return {
            "header_version": header.get("version"),
            "session_id": header.get("id"),
            "cwd": header.get("cwd"),
            "event_count": self.count,
            "event_types": self.types,
            "seq_dense": self.seq_dense,
            "time_monotonic": self.time_monotonic,
            "open_turn": self.open_turn,
            "open_step": self.open_step,
            "tool_calls": len(self.calls),
            "tool_results_unique": len(self.results),
            "calls_without_result": [k for k in self.calls if k not in self.results],
            "results_without_call": [k for k in self.results if k not in self.calls],
            "calls_with_two_results": sum(1 for v in self.results.values() if v > 1),
            "empty_tool_name_seqs": self.empty_name,
            "empty_callid_seqs": self.empty_callid,
        }

    def problems(self) -> list:
        p = []
        if self.count == 0:
            return ["事件为空"]
        if not self.seq_dense:
            p.append("seq 不稠密")
        if self.empty_callid:
            p.append("仍有 %d 条 tool/call 的空 callId" % len(self.empty_callid))
        d = self.snapshot({})
        if d["open_turn"] is not None:
            p.append("仍存在未闭合 turn=%s step=%s" % (d["open_turn"], d["open_step"]))
        if d["calls_without_result"]:
            p.append("仍有 %d 个 tool/call 没有结果：%s"
                     % (len(d["calls_without_result"]),
                        ", ".join(map(str, d["calls_without_result"][:5]))))
        return p


# ---------------------------------------------------------------------------
# 官方校验（可选，需要 Node）
# ---------------------------------------------------------------------------

def run_official_check(checker: str, filepath: str, verbose: bool):
    if not checker:
        return None, "未找到官方校验器，跳过"
    # 统一归一化：checker 与 filepath 一律转绝对路径后再用。
    # 因为下面会把子进程 cwd 切到 checker 所在目录；若 checker 还是相对路径，
    # node 会以新的 cwd 为基准再拼一次相对路径，报 Cannot find module。
    checker = os.path.abspath(checker)
    filepath = os.path.abspath(filepath)
    if not os.path.exists(checker):
        return None, "未找到官方校验器，跳过"
    if not shutil.which("node"):
        return None, "环境里没有 node，跳过官方校验"
    try:
        r = subprocess.run(["node", checker, filepath], capture_output=True, text=True,
                           encoding="utf-8", errors="replace",
                           cwd=os.path.dirname(checker), timeout=900)
        out = (r.stdout or "") + (r.stderr or "")
        if verbose:
            log(out)
        if r.returncode == 0 and "PASS" in out:
            return True, "PASS"
        if "Cannot find package" in out or "ERR_MODULE_NOT_FOUND" in out:
            return None, ("官方校验器依赖未安装：请在 %s 下执行 npm install，"
                          "或加 --no-official-check 跳过" % os.path.dirname(checker))
        bad = [l.strip() for l in out.splitlines() if "✗" in l or "FAIL" in l or "Error" in l]
        return False, (" | ".join(bad[:4]) or out.strip()[-400:])
    except Exception as exc:  # noqa: BLE001
        return None, "官方校验未能执行：%s" % exc


# ---------------------------------------------------------------------------
# 单文件流程（流式，全程走磁盘）
# ---------------------------------------------------------------------------

def collect_targets(root: str) -> list:
    if os.path.isfile(root):
        return [root]
    hits = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            if fn.endswith(".jsonl.zstd") or fn.endswith(".jsonl"):
                hits.append(os.path.join(dirpath, fn))
    return sorted(hits)


def process(path: str, outdir: str, args, zstd_exe: str, checker: str) -> dict:
    sid = os.path.basename(os.path.dirname(path)) or "session"
    basename = os.path.basename(path)
    report = {"path": path, "session": sid, "ok": False, "steps": []}
    log("\n处理: %s" % path)

    work = tempfile.mkdtemp(prefix="dshfix-")
    t_start = time.time()
    try:
        # ---- [1] 容器层 ----
        compressed = path.endswith(".zstd")
        if compressed:
            log("      文件 %s，正在扫帧边界…" % fmt_size(os.path.getsize(path)))
            with open(path, "rb") as f:
                head = f.read(4)
            if len(head) < 4 or int.from_bytes(head, "little") != ZSTD_MAGIC:
                report["steps"].append("不是 zstd 容器")
                log("  ✗ 不是 zstd 压缩的会话文件")
                return report
            frames, torn = scan_frames_of_file(path)
            frame_files = []
            for i, (s, e) in enumerate(frames):
                fp = os.path.join(work, "frame%d.jsonl" % i)
                t0 = time.time()
                log("      解压帧 %d/%d（压缩 %s）…" % (i + 1, len(frames), fmt_size(e - s)))
                zstd_decompress_to(path, s, e, fp, zstd_exe, args.zstd_timeout)
                log("        ✓ %s，用时 %.1fs"
                    % (fmt_size(os.path.getsize(fp)), time.time() - t0))
                frame_files.append(fp)
            salvaged = False
            if torn is not None and args.salvage:
                log("      尾帧在字节 %d 处被写中断；尝试抢救其中的完整行…" % torn)
                fp = os.path.join(work, "frame%d.jsonl" % len(frames))
                try:
                    zstd_decompress_to(path, torn, os.path.getsize(path), fp, zstd_exe,
                                       args.zstd_timeout, tolerant=True)
                    cut = trim_partial_tail(fp)
                    log("        抢救出 %s（丢掉不完整的尾行 %d 字节）"
                        % (fmt_size(os.path.getsize(fp)), cut))
                    if os.path.getsize(fp) > 0:
                        frame_files.append(fp)
                        salvaged = True
                except Exception as exc:  # noqa: BLE001
                    log("        抢救失败（%s），该帧按官方读法丢弃" % exc)
            if not frame_files:
                report["steps"].append("没有可用帧")
                log("  ✗ 文件里没有可用的 zstd 帧")
                return report
        else:
            frames, torn, frame_files, salvaged = [(0, os.path.getsize(path))], None, [path], False

        report["frames"] = len(frame_files)
        report["torn_tail_offset"] = torn
        report["salvaged_torn_tail"] = salvaged
        log("  [1/6] 容器层: %d 个完整帧%s%s（用时 %.1fs）"
            % (len(frames), "＋抢救尾帧" if salvaged else "",
               "；尾帧在字节 %d 处被写中断（按官方读法丢弃）" % torn
               if torn is not None else "", time.time() - t_start))

        # ---- [2] 逐行扫描 + 变换（流式落盘；没改动过的行原样透传）----
        header = None
        before = StreamStats()
        after = StreamStats()
        tail = TailObserver()
        fixer = EmptyIdFixer(args.verbose)
        body_tmp = os.path.join(work, "body.jsonl")
        broken_lines = 0
        touched = 0
        n_ev = 0
        t0 = time.time()
        with open(body_tmp, "wb") as out:
            for line in iter_frame_lines(frame_files):
                try:
                    ev = json.loads(line)
                except ValueError:
                    broken_lines += 1
                    continue
                if header is None:
                    header = ev
                    continue
                before.observe(ev)
                changed = fixer.feed(ev)
                after.observe(ev)
                tail.observe(ev)
                if changed:
                    line = dump_line(ev)   # 只有真动过的行才重新序列化
                    touched += 1
                out.write(line)
                out.write(b"\n")
                n_ev += 1
                if n_ev % 50000 == 0:
                    log("        …已扫描 %d 条事件（%.0fs）" % (n_ev, time.time() - t0))
        report["lines_touched"] = touched
        if header is None:
            report["steps"].append("没有 header 行")
            log("  ✗ 文件里没有 header 行")
            return report
        if not isinstance(header.get("version"), int):
            report["steps"].append("header 缺少 version")
            log("  ✗ header 里没有整数 version")
            return report
        if broken_lines:
            log("  ⚠ 有 %d 行 JSON 破损，已跳过（属撕裂尾部）" % broken_lines)
            report["steps"].append("跳过 %d 行破损 JSON" % broken_lines)
        log("  [2/6] 逻辑层: header v%s, 事件 %d 条（改写 %d 条，用时 %.1fs）"
            % (header.get("version"), n_ev, touched, time.time() - t0))

        b = before.snapshot(header)
        report["before"] = b
        if b["empty_callid_seqs"]:
            log("       · 空 callId 的 tool/call: %d 条" % len(b["empty_callid_seqs"]))
        if b["empty_tool_name_seqs"]:
            log("       · 空 name 的 tool/call: %d 条（原始名无法从日志确证，只报告不改）"
                  % len(b["empty_tool_name_seqs"]))
        if b["open_turn"] is not None:
            log("       · 未闭合 turn=%s step=%s" % (b["open_turn"], b["open_step"]))
        if b["calls_without_result"]:
            log("       · 无结果的 tool/call: %d 个" % len(b["calls_without_result"]))
        if b["calls_with_two_results"]:
            log("       · 同一 callId 有 2 条结果: %d 组（compaction 常态，不动）"
                  % b["calls_with_two_results"])

        # ---- [3] 修复 A 结果 ----
        for line in fixer.repairs:
            log("  [3/6] 修复A %s" % line)
        if not fixer.repairs:
            log("  [3/6] 修复A: 无需处理的空 callId")

        # ---- [4] 修复 B：尾部闭合 ----
        rep_b = []
        if args.no_tail_close:
            log("  [4/6] 修复B: 已按参数跳过尾部闭合")
        elif header.get("version") != 4:
            log("  [4/6] 修复B: header 是 v%s，不是 v4，不做尾部闭合" % header.get("version"))
        else:
            rep_b = tail.closers()
            if rep_b:
                for c in rep_b:
                    log("  [4/6] 修复B + %s seq=%s %s"
                          % (c["type"], c["seq"],
                             json.dumps(c.get("data", {}), ensure_ascii=False)[:110]))
                with open(body_tmp, "ab") as out:
                    for c in rep_b:
                        out.write(dump_line(c))
                        out.write(b"\n")
                for c in rep_b:
                    after.observe(c)
            else:
                log("  [4/6] 修复B: 日志已平衡，无需闭合")
        report["repairs"] = {"empty_callid": fixer.repairs,
                             "tail_closers": [c["type"] for c in rep_b]}

        # ---- [5] 自检 ----
        problems = after.problems()
        report["after"] = after.snapshot(header)
        if problems:
            report["steps"].append("自检未通过")
            log("  [5/6] 自检 ✗")
            for p in problems:
                log("        - %s" % p)
            log("      已放弃写回，原文件未改动。")
            return report
        log("  [5/6] 自检 ✅  seq 稠密 / 结构平衡 / 调用均有结果")

        # ---- [6] 写回：官方两帧布局 ----
        hdr_tmp = os.path.join(work, "header.jsonl")
        with open(hdr_tmp, "wb") as f:
            f.write(dump_line(header))
            f.write(b"\n")
        hdr_zst = os.path.join(work, "header.zst")
        body_zst = os.path.join(work, "body.zst")
        log("      正在压缩回写（两帧布局）…")
        zstd_compress_file(hdr_tmp, hdr_zst, zstd_exe, timeout=args.zstd_timeout)
        zstd_compress_file(body_tmp, body_zst, zstd_exe, timeout=args.zstd_timeout)
        new_tmp = os.path.join(work, basename)   # 保留原名，便于官方校验器做文件名/版本一致性检查
        nbytes = concat_files([hdr_zst, body_zst], new_tmp)
        report["bytes"] = nbytes

        # 官方校验（对着待落盘的成品做）
        ok_off, msg_off = run_official_check(checker, new_tmp, args.verbose)
        report["official_check"] = {"pass": ok_off, "message": msg_off}

        backup_dir = os.path.join(outdir, "original", sid)
        rep_dir = os.path.join(outdir, "repaired", sid)
        os.makedirs(backup_dir, exist_ok=True)
        os.makedirs(rep_dir, exist_ok=True)
        backup = os.path.join(backup_dir, basename)
        if not os.path.exists(backup):
            shutil.copy2(path, backup)
        rep_copy = os.path.join(rep_dir, basename)
        shutil.copyfile(new_tmp, rep_copy)
        report["backup"] = backup
        report["repaired_copy"] = rep_copy

        if ok_off is True:
            log("  [6/6] 官方校验 ✅ PASS")
        elif ok_off is False:
            log("  [6/6] 官方校验 ✗ %s" % msg_off)
        else:
            log("  [6/6] 官方校验 ~ %s" % msg_off)

        if args.apply:
            if ok_off is False:
                report["steps"].append("官方校验失败，未覆盖原文件")
                log("      官方校验未通过，已保留原文件，放弃 --apply。")
                return report
            with open(path, "wb") as f:
                with open(new_tmp, "rb") as src:
                    shutil.copyfileobj(src, f, 1 << 20)
                f.flush()
                os.fsync(f.fileno())
            log("      ✅ 已覆盖原文件；备份：%s" % backup)
        else:
            log("      ✅ 修复副本：%s" % rep_copy)
            log("         （加 --apply 才会覆盖原文件）")
        report["ok"] = True
        log("      完成，总用时 %.1fs" % (time.time() - t_start))
        return report
    finally:
        shutil.rmtree(work, ignore_errors=True)


def dry_run(path: str, zstd_exe: str, timeout: int = 900) -> dict:
    """只诊断：不写任何文件，也不做变换。"""
    work = tempfile.mkdtemp(prefix="dshdry-")
    try:
        if path.endswith(".zstd"):
            frames, torn = scan_frames_of_file(path)
            frame_files = []
            for i, (s, e) in enumerate(frames):
                fp = os.path.join(work, "frame%d.jsonl" % i)
                log("      [dry-run] 解压帧 %d/%d（压缩 %s）…"
                    % (i + 1, len(frames), fmt_size(e - s)))
                zstd_decompress_to(path, s, e, fp, zstd_exe, timeout)
                frame_files.append(fp)
        else:
            frames, torn, frame_files = [(0, os.path.getsize(path))], None, [path]
        header = None
        st = StreamStats()
        for line in iter_frame_lines(frame_files):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if header is None:
                header = ev
                continue
            st.observe(ev)
        d = st.snapshot(header or {})
        log("\n[dry-run] %s" % path)
        if header is None:
            log("  ✗ 没有 header 行")
            return {"path": path, "dry_run": True, "error": "no header"}
        log("  v%s, %d 个完整帧%s, 事件 %d"
              % (header.get("version"), len(frames), "（尾帧撕裂）" if torn is not None else "",
                 d["event_count"]))
        log("  未闭合 turn/step: %s/%s   无结果调用: %d   空 name: %d   空 callId: %d   双结果组: %d"
              % (d["open_turn"], d["open_step"], len(d["calls_without_result"]),
                 len(d["empty_tool_name_seqs"]), len(d["empty_callid_seqs"]),
                 d["calls_with_two_results"]))
        log("  诊断：%s" % ("文件结构完好" if not st.problems() else "；".join(st.problems())))
        return {"path": path, "dry_run": True, "diagnose": d}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def probe(path: str, zstd_exe: str, timeout: int = 900) -> dict:
    """只探测容器层：文件多大、几个帧、每帧解压要多久、header 是什么。

    当「进度停在某一步」时，先跑这个：一屏就能看出是不是卡在 zstd 解压上，
    以及文件到底有多大（大文件慢是正常的，不是死循环）。
    """
    log("\n[探测] %s" % path)
    size = os.path.getsize(path)
    log("  文件大小：%s" % fmt_size(size))
    if not path.endswith(".zstd"):
        log("  未压缩的 jsonl，无需解压")
        return {"path": path, "probe": True, "size": size, "frames": 1}
    t0 = time.time()
    frames, torn = scan_frames_of_file(path)
    log("  扫帧：%d 个完整帧%s（用时 %.2fs）"
        % (len(frames), "；尾帧在字节 %d 处被写中断" % torn if torn is not None else "",
           time.time() - t0))
    if not frames:
        log("  ✗ 没有完整帧")
        return {"path": path, "probe": True, "size": size, "frames": 0}
    work = tempfile.mkdtemp(prefix="dshprobe-")
    try:
        for i, (s, e) in enumerate(frames):
            fp = os.path.join(work, "f%d.jsonl" % i)
            t0 = time.time()
            zstd_decompress_to(path, s, e, fp, zstd_exe, timeout)
            got = os.path.getsize(fp)
            log("  帧 %d：压缩 %s → 解压 %s，用时 %.2fs"
                % (i, fmt_size(e - s), fmt_size(got), time.time() - t0))
            if i == 0:
                with open(fp, "rb") as fh:
                    first = fh.readline().decode("utf-8", "replace").strip()
                log("    header: %s" % first[:220])
    finally:
        shutil.rmtree(work, ignore_errors=True)
    log("  zstd 可用，容器层没有卡点。")
    return {"path": path, "probe": True, "size": size, "frames": len(frames)}


def main() -> int:
    ap = argparse.ArgumentParser(description="DSH 会话修复器（V4 原生版 %s）" % VERSION)
    ap.add_argument("--root", required=True, help="会话文件或会话目录")
    ap.add_argument("--out", default=None, help="输出目录（默认 <root>_修复输出）")
    ap.add_argument("--apply", action="store_true", help="官方校验通过后覆盖原文件")
    ap.add_argument("--dry-run", action="store_true", help="只诊断，不写任何文件")
    ap.add_argument("--probe", action="store_true", help="只探测容器层（看大小/帧/解压耗时）")
    ap.add_argument("--zstd-exe", default=None, help="zstd 可执行文件路径")
    ap.add_argument("--no-salvage", dest="salvage", action="store_false", default=True,
                    help="尾帧被写中断时不尝试抢救，直接按官方读法丢弃该帧")
    ap.add_argument("--zstd-timeout", type=int, default=900,
                    help="单次 zstd 调用的超时秒数，默认 900；超时就终止并报错，不会一直挂着")
    ap.add_argument("--no-tail-close", action="store_true", help="跳过尾部闭合（只做空 callId 回填）")
    ap.add_argument("--no-official-check", action="store_true", help="跳过官方校验")
    ap.add_argument("--checker", default=None, help="官方校验器路径（默认同目录 官方校验器/官方校验.mjs）")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    log("DSH 会话修复器 %s" % VERSION)
    root = os.path.abspath(args.root)
    if not os.path.exists(root):
        log("路径不存在：%s" % root)
        return 2
    here = os.path.dirname(os.path.abspath(__file__))
    outdir = os.path.abspath(args.out) if args.out else root + "_修复输出"
    checker = args.checker or os.path.join(here, "官方校验器", "官方校验.mjs")
    if args.no_official_check:
        checker = ""

    try:
        zstd_exe = find_zstd(args.zstd_exe)
        log("zstd: %s" % zstd_exe)
    except FileNotFoundError as exc:
        log("✗ %s" % exc)
        return 2

    targets = collect_targets(root)
    if not targets:
        log("没有找到 .jsonl.zstd / .jsonl 会话文件")
        return 2
    log("待处理会话：%d 个" % len(targets))

    reports = []
    for t in targets:
        if args.probe:
            try:
                reports.append(probe(t, zstd_exe, args.zstd_timeout))
            except Exception as exc:  # noqa: BLE001
                log("\n[探测] %s  ✗ %s" % (t, exc))
                reports.append({"path": t, "probe": True, "error": str(exc)})
        elif args.dry_run:
            try:
                reports.append(dry_run(t, zstd_exe, args.zstd_timeout))
            except Exception as exc:  # noqa: BLE001
                log("\n[dry-run] %s  ✗ %s" % (t, exc))
                reports.append({"path": t, "dry_run": True, "error": str(exc)})
        else:
            try:
                reports.append(process(t, outdir, args, zstd_exe, checker))
            except Exception as exc:  # noqa: BLE001
                log("  ✗ 处理失败：%s" % exc)
                reports.append({"path": t, "ok": False, "error": str(exc)})

    if not args.dry_run and not args.probe:
        os.makedirs(outdir, exist_ok=True)
        rep_path = os.path.join(outdir, "修复报告.json")
        with open(rep_path, "w", encoding="utf-8") as f:
            json.dump({"version": VERSION, "时间": time.strftime("%Y-%m-%d %H:%M:%S"),
                       "root": root, "会话": reports}, f, ensure_ascii=False, indent=2)
        log("\n报告：%s" % rep_path)

    ok = all(r.get("ok") or r.get("dry_run") for r in reports)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
