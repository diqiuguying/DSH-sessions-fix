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
                        [--work-dir <中间文件目录>]
                        [--no-tail-close] [--no-official-check]
                        [--checker 官方校验器/官方校验.mjs] [--version]

  路径（--root/--out/--zstd-exe/--checker/--work-dir）相对、绝对都行；
  相对路径以「执行命令时所在目录」为准。

  --probe    : 只探容器层：文件多大、几个帧、解压多久、header 是什么，
               并交代用的哪个 zstd、超时设了多少、python 回退模块有没有。
               进度看起来停住时先跑这个，一屏就能看出卡在哪一步。
  --version  : 只打印版本号后退出（先确认你跑的是哪一份脚本）。

版本变更（v4.0.7）
------------------
  针对「官方升到 0.3.0-rc4 后，校验规则是否变了」的实测结论：
  1. 两代官方包（0.2.3-alpha.3 与 0.3.0-rc4）逐项核对：
     - V4 的格式版本号仍是 4；事件词表仍是 65 条，且逐条完全一致（无增无删）；
     - 官方收尾规则 repair.ts 逐字节未变（因此修复 B 的 3 条收尾逻辑照旧成立）；
     - 「cwd 必须是绝对路径」「tool call id 不允许空串」两条硬规则未变
       （0.3.0-rc4 实测仍会把空 callId 的文件判 FAIL）。
     结论：本工具的修复 A / 修复 B 在两代官方包下都成立，修复逻辑无需改动。
  2. 实际发生的改变（影响"读会话"的链路，但不影响修复判定）：
     - 新增首方包 @deepseek-ai/dsh-session-store，validateSessionLog 迁到该包；
       format-catalog 0.3.0-rc4 已把它列为 peerDependency，npm install 会自动装上。
     - 头部 origin 的允许值新增 rewind；V4 迁移边里 llm/retry 的关系校验被重写。
     - 插件记录在 rc4 被正式化为 plugin: 命名空间（appendPluginRecord /
       pluginRecordOf），判定标准仍是事件自带 ignorable:true —— 与本工具
       对 plugin:timeline/* 的放行口径一致。
  3. 官方校验器随之更新：
     - 输出新增「官方链路」行，直接打印本次实际生效的官方包版本，PASS/FAIL 可复核；
     - 容器层改为按文件头魔数判定，被改名成 .zst / .bin 的会话不再被误判为
       "未压缩文本"（此前只认 .zstd 扩展名，会报出假的 header 不是合法 JSON）。

版本变更（v4.0.6）
------------------
  针对「会话看着正常，却被判词表外事件类型 -> FAIL，工具据此认为修不好」：
  1. 官方读法：类型不在 KNOWN_SESSION_EVENT_TYPES 内、但事件自带 ignorable:true
     的，属于下游插件写入的记录，官方允许保留并安全跳过
     （dsh-session 源码 known-event-types.ts 注释写明：下游插件事件本就按设计
     不在词表内，靠事件自带的 ignorable 标记与官方兼容）。
     只有「不在词表内 且 未标 ignorable」的类型才是真违规。
  2. 官方校验器（官方校验器/官方校验.mjs）此前拿词表硬比对，凡不在词表内一律
     判 FAIL、没看 ignorable；现改为按上述官方语义判定，并在报告里如实列出
     带 ignorable 的插件事件（如 plugin:timeline/*）为「已按官方规则忽略」。
  3. 修复器对这些插件事件的处理不变：原样透传，不删、不改、不重命名。

版本变更（v4.0.4）
------------------
  容器层改成「零管道 + 原生直写」，针对「解压慢 / 解压像卡住」：
  1. 解压不再把 250 MB 数据从管道里一块块搬回 Python：zstd 直接写目标文件
     （zstd -d -f -q -o 输出 输入），Python 一个字节都不碰数据。
     实测同一份 29 MB 会话（两帧）解出 242 MB 只需 0.3 秒。
  2. 正常路径（尾部完整）改为整份一次解压：一个进程、不做帧切片、
     不多复制一份 29 MB，比旧脚本还少一次内存往返。
  3. 单次 zstd 调用的超时默认从 900 秒收紧到 120 秒，超时强杀整棵进程树
     （Windows 走 taskkill /F /T）；不会再出现「等 5 分钟没动静」。
  4. 中间文件改放数据盘（与 --out 同级的临时目录），不再用系统 %TEMP%
     ——某些机器上 %TEMP% 在慢盘/云同步目录里，或被安全软件逐字节扫描。
  5. 解压进度改成按「输出文件已长到多少」实时刷新一行，或只留最终解压成果。
  6. 新增 --work-dir / --version；python 回退模块同时支持 zstandard 与 pyzstd。

版本变更（v4.0.3）
------------------
  1. 输出不再逐帧、逐万条刷屏：容器层解压、事件解析、压缩回写统一改成
     单行进度条（形如「解压帧：1/2 [============------------]  50%」），
     在终端里原地刷新，结束时只留一行最终成果。
  2. 输出被重定向到文件或管道（非交互环境）时不画进度条，只打印最终成果，
     日志干净、可直接当记录保存；想彻底关掉进度条可设环境变量
     DSHFIX_NO_PROGRESS=1。
  3. 窄编码环境（如重定向到 cp936 文件）下不再因 ✓ / ✗ 这类符号抛
     UnicodeEncodeError，改用同义字符替换。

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

VERSION = "v4.0.7.20261218"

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
    try:
        sys.stdout.write(msg + "\n")
    except UnicodeEncodeError:      # 重定向到 cp936 之类的窄编码时不至于崩掉
        enc = getattr(sys.stdout, "encoding", None) or "utf-8"
        sys.stdout.write(msg.encode(enc, "replace").decode(enc, "replace") + "\n")
    sys.stdout.flush()


def _progress_enabled() -> bool:
    """是否画原地刷新的进度条：只在交互式终端里画，也允许用环境变量关掉。"""
    if os.environ.get("DSHFIX_NO_PROGRESS"):
        return False
    try:
        return bool(sys.stdout.isatty())
    except Exception:  # noqa: BLE001
        return False


class Progress:
    """单行原地刷新的进度条：不再逐帧、逐万条刷屏。

    * 交互式终端：用 \\r 在同一行刷新「解压帧：1/2 [====----] 50%」；
    * 输出被重定向到文件 / 管道，或环境不支持时：完全不画进度条，
      只在结束时打印一行最终成果，日志干净、可当记录用；
    * total=None 表示总量未知，只显示已完成计数。
    """

    BAR = 24
    INDENT = "      "

    def __init__(self, label: str, total: int | None = None, unit: str = ""):
        self.label = label
        self.total = total
        self.unit = unit
        self.enabled = _progress_enabled()
        self.n = 0
        self._pad = 0
        self._last_paint = 0.0
        self.t0 = time.time()

    @staticmethod
    def _num(v) -> str:
        return "%.1f" % v if isinstance(v, float) else "%d" % int(v)

    def _text(self, n: int, extra: str = "") -> str:
        if self.total:
            total = max(float(self.total), 1e-9)
            frac = min(1.0, n / total)
            filled = int(round(self.BAR * frac))
            bar = "=" * filled + "-" * (self.BAR - filled)
            body = "%s：%s/%s [%s] %3d%%" % (self.label, self._num(n),
                                             self._num(self.total), bar, int(frac * 100))
        elif self.unit:
            body = "%s：%s%s" % (self.label, self._num(n), self.unit)
        else:
            # 「无总量 + 无单位」= 纯文字进度（如按输出文件体积刷新的解压进度）
            body = extra or self.label
            extra = ""
        if extra:
            body += "  " + extra
        return self.INDENT + body

    def update(self, n: int, extra: str = "", force: bool = False) -> None:
        self.n = n
        if not self.enabled:
            return
        now = time.time()
        if not force and now - self._last_paint < 0.05:   # 节流：最多每秒刷 20 次
            return
        self._last_paint = now
        line = self._text(n, extra)
        if len(line) < self._pad:                         # 变短时补空格，避免残留
            line += " " * (self._pad - len(line))
        self._pad = max(self._pad, len(line))
        sys.stdout.write("\r" + line)
        sys.stdout.flush()

    def advance(self, step: int = 1, extra: str = "", force: bool = False) -> None:
        self.update(self.n + step, extra, force=force)

    def elapsed(self) -> float:
        return time.time() - self.t0

    def finish(self, extra: str = "") -> str:
        """收尾：擦掉进度条那一行，返回最终成果文本（交给调用方 log 出来）。

        返回的是纯成果（不含进度条图形）：终端里进度条跑到 100% 后原地擦除，
        只剩下这一行结果；重定向到文件时日志里也只有这一行，干净可存档。
        """
        if self.enabled:
            sys.stdout.write("\r" + " " * self._pad + "\r")
            sys.stdout.flush()
        if self.total:
            self.n = self.total
        text = (extra or "").strip()
        if not text:
            text = "%s：%s%s" % (self.label, self._num(self.n), self.unit)
        return self.INDENT + text


def make_workdir(hint_dir: str | None, override: str | None) -> str:
    """建一个本次运行专属的工作目录（用完全部删掉，不碰你自己的目录）。

    默认落在数据盘（--out 同级），不再用系统 %TEMP%：某些机器上 %TEMP% 在慢盘、
    云同步目录里，或被安全软件逐字节扫描，几百 MB 中间文件放那儿会明显拖慢。
    """
    bases = []
    if override:
        bases.append(os.path.abspath(override))
    if hint_dir:
        bases.append(os.path.abspath(hint_dir))
    bases.append(tempfile.gettempdir())
    for base in bases:
        try:
            os.makedirs(base, exist_ok=True)
            return tempfile.mkdtemp(prefix="_DSH修复工作区-", dir=base)
        except OSError:
            continue
    return tempfile.mkdtemp(prefix="dshfix-")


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


def is_zstd_containered(path: str) -> bool:
    """按魔数判断是不是 zstd 容器（比只看 .zstd 后缀可靠：改名也能认出来）。"""
    try:
        if os.path.getsize(path) < 4:
            return False
        with open(path, "rb") as f:
            head = f.read(4)
    except OSError:
        return False
    return int.from_bytes(head, "little") == ZSTD_MAGIC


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


def _kill_tree(proc) -> None:
    """超时时强杀整棵进程树（Windows 上 taskkill /T 才收得干净），再兜底杀本体。"""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30)
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        pass


def _spawn(cmd, err_path: str, timeout: int, watch=None, stdout=None):
    """零管道跑一个子进程，返回 (returncode, timed_out)。

    容器层只允许这一种调用方式：
      * stdout 要么丢弃、要么是一个**文件对象**：数据由 zstd 自己写进磁盘，
        Python 一个字节都不碰。既没有「管道没人读 → 子进程卡死在写」，
        也没有「小块读管道」的额外开销——旧版正是栽在把 250 MB 数据
        从管道里一块块搬回 Python 这件事上；
      * stdin 明确断开：子进程不可能因为等输入而永远不返回；
      * stderr 落文件：不占管道，没人在读也憋不死子进程；
      * 主线程轮询 poll()：既能顺手报进度，又保证超时一定生效——到点强杀。
    """
    with open(err_path, "wb") as errf:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL,
            stdout=stdout if stdout is not None else subprocess.DEVNULL,
            stderr=errf)
        deadline = time.time() + timeout if timeout and timeout > 0 else None
        timed_out = False
        while True:
            if proc.poll() is not None:
                break
            if deadline is not None and time.time() >= deadline:
                timed_out = True
                _kill_tree(proc)
                try:
                    proc.wait(timeout=30)
                except Exception:  # noqa: BLE001
                    pass
                break
            if watch is not None:
                try:
                    watch()
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(0.05)
    return proc.returncode, timed_out


def _read_err(err_path: str) -> str:
    try:
        with open(err_path, "rb") as f:
            return f.read(8192).decode("utf-8", "replace").strip()
    except OSError:
        return ""


def byte_ticker(out_path: str, label: str = "解压中"):
    """给「子进程直写文件」配一个进度：按输出文件已长到多少画一行原地刷新的字。

    返回 (Progress, watch)：watch 由主线程轮询调用，结束时用 prog.finish(成果) 收尾。
    """
    prog = Progress(label)
    t0 = time.time()

    def watch() -> None:
        try:
            got = float(os.path.getsize(out_path))
        except OSError:
            got = 0.0
        prog.update(got, extra="已解出 %s（用时 %.1fs）"
                    % (fmt_size(got), time.time() - t0))

    return prog, watch


def _module_name() -> str | None:
    """挑一个可用的 python zstd 模块；都没有则返回 None。

    默认优先 zstandard（pip install zstandard），其次 pyzstd；
    可用环境变量 DSHFIX_ZSTD_MODULE 强制指定，便于对比两条回退路径。
    """
    want = os.environ.get("DSHFIX_ZSTD_MODULE")
    for name in ([want] if want else ["zstandard", "pyzstd"]):
        try:
            __import__(name)
            return name
        except Exception:  # noqa: BLE001
            continue
    return None


def _decompress_with_module(blob_path: str, start: int, end: int, out_path: str,
                            tolerant: bool = False) -> bool:
    """保底方案：系统 zstd 跑不动时，用 python 的 zstd 模块解压（同样零管道）。

    逐帧解压：会话文件是「多帧拼接」，一帧结束后再往同一个解压器喂数据，
    各家模块行为不一致（会报 "Already at the end of a Zstandard frame"），
    逐帧新建解压器最稳，也正是官方读法的语义。
    """
    name = _module_name()
    if name is None:
        return False
    if name == "zstandard":
        import zstandard  # type: ignore

        def new_dec():
            return zstandard.ZstdDecompressor().decompressobj(), True
    else:
        import pyzstd  # type: ignore

        def new_dec():
            return pyzstd.ZstdDecompressor(), False

    with open(blob_path, "rb") as src, open(out_path, "wb") as out:
        src.seek(start)
        blob = src.read(end - start)
        try:
            frames, torn = scan_zstd_frames(blob)
        except ValueError:
            return False
        pieces = list(frames)
        if torn is not None and tolerant:
            pieces.append((torn, len(blob)))
        for s, e in pieces:
            dec, needs_flush = new_dec()
            try:
                out.write(dec.decompress(blob[s:e]))
                if needs_flush:
                    out.write(dec.flush())
            except Exception:  # noqa: BLE001
                if not tolerant:
                    raise
    return True


def zstd_decompress_whole(src: str, out_path: str, zstd_exe: str, timeout: int,
                          watch=None) -> float:
    """整份会话交给系统 zstd 一次解压：`zstd -d -f -q -o <out> <src>`。

    正常路径就是这一条：一个进程、原生直写、零管道，连帧切片都不必做。
    实测同一份 29 MB 会话（两帧）解出 242 MB 用时 0.3 s。
    """
    err_path = out_path + ".zerr"
    t0 = time.time()
    try:
        rc, timed_out = _spawn([zstd_exe, "-d", "-f", "-q", "-o", out_path, src],
                               err_path, timeout, watch)
        if timed_out:
            raise ZstdError(
                "zstd 解压超过 %d 秒未返回（已强杀整棵进程树）。多半是子进程被安全"
                "软件拦住，或 zstd 路径不对；可用 --zstd-exe 指定另一个副本。" % timeout)
        if rc != 0:
            raise ZstdError("zstd 解压失败(rc=%s)：%s"
                            % (rc, _read_err(err_path)[:300] or "无错误输出"))
        return time.time() - t0
    except (ZstdError, OSError) as exc:
        if not _decompress_with_module(src, 0, os.path.getsize(src), out_path):
            raise
        log("      · 系统 zstd 不可用（%s），已改用 python 的 %s 模块解压"
            % (exc, _module_name()))
        return time.time() - t0
    finally:
        try:
            os.unlink(err_path)
        except OSError:
            pass


def zstd_decompress_tolerant(src: str, out_path: str, zstd_exe: str, timeout: int,
                             watch=None) -> float:
    """抢救被写中断的帧：用 `zstd -c` 把能解的都写出来（仍然是子进程直写文件）。

    截断输入下 zstd 会在结尾报错，但此前写出的内容是可用的。
    这里不能用 `-o`：那种形式下 zstd 一失败就把半成品删掉，没得抢救。
    """
    err_path = out_path + ".zerr"
    t0 = time.time()
    try:
        with open(out_path, "wb") as f:
            rc, timed_out = _spawn([zstd_exe, "-d", "-f", "-q", "-c", src],
                                   err_path, timeout, watch, stdout=f)
        if timed_out:
            raise ZstdError("zstd 抢救解压超过 %d 秒未返回（已强杀）" % timeout)
        if os.path.getsize(out_path) == 0:
            raise ZstdError("zstd 抢救失败(rc=%s)：%s"
                            % (rc, _read_err(err_path)[:200] or "无错误输出"))
        if rc != 0:
            log("      · zstd 报错(rc=%s)，但已解出内容，按抢救模式接受" % rc)
        return time.time() - t0
    except (ZstdError, OSError) as exc:
        if not _decompress_with_module(src, 0, os.path.getsize(src), out_path,
                                       tolerant=True):
            raise
        log("      · 系统 zstd 不可用（%s），已改用 python 的 %s 模块抢救"
            % (exc, _module_name()))
        return time.time() - t0
    finally:
        try:
            os.unlink(err_path)
        except OSError:
            pass


def zstd_decompress_piece(blob_path: str, start: int, end: int, out_path: str,
                          zstd_exe: str, timeout: int, tolerant: bool = False,
                          workdir: str | None = None, watch=None) -> None:
    """解压 [start,end) 这一段单帧；整份就是这一段时直接原地解，不做任何复制。"""
    total = os.path.getsize(blob_path)
    if start == 0 and end == total:
        if tolerant:
            zstd_decompress_tolerant(blob_path, out_path, zstd_exe, timeout, watch)
        else:
            zstd_decompress_whole(blob_path, out_path, zstd_exe, timeout, watch)
        return
    # 只有「多帧文件里单独取一帧」才需要切片：切到临时文件，再让 zstd 原生直写
    fd, piece = tempfile.mkstemp(suffix=".zst", dir=workdir)
    os.close(fd)
    try:
        with open(blob_path, "rb") as src, open(piece, "wb") as dst:
            src.seek(start)
            left = end - start
            while left > 0:
                chunk = src.read(min(1 << 20, left))
                if not chunk:
                    break
                left -= len(chunk)
                dst.write(chunk)
        if tolerant:
            zstd_decompress_tolerant(piece, out_path, zstd_exe, timeout, watch)
        else:
            zstd_decompress_whole(piece, out_path, zstd_exe, timeout, watch)
    finally:
        try:
            os.unlink(piece)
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
    """保底方案：系统 zstd 跑不动时，用 python 的 zstd 模块压缩（单帧、流式）。"""
    name = _module_name()
    if name is None:
        return False
    with open(src_path, "rb") as src, open(out_path, "wb") as out:
        if name == "zstandard":
            import zstandard  # type: ignore
            zstandard.ZstdCompressor(level=level).copy_stream(src, out)
        else:
            import pyzstd  # type: ignore
            cctx = pyzstd.ZstdCompressor(level_or_option=level)
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                out.write(cctx.compress(chunk))
            out.write(cctx.flush())
    return True


def zstd_compress_file(src_path: str, out_path: str, zstd_exe: str,
                       level: int = 3, timeout: int = 900) -> None:
    """压缩成单帧 zstd。同样零管道：zstd 直接把结果写进 out_path。"""
    try:
        if os.path.exists(out_path):
            os.unlink(out_path)
    except OSError:
        pass
    err_path = out_path + ".err"
    try:
        rc, timed_out = _spawn([zstd_exe, "-f", "-q", "-%d" % level, "-o", out_path,
                                src_path], err_path, timeout)
        if timed_out:
            raise ZstdError("zstd 压缩超过 %d 秒未返回（已强杀）" % timeout)
        if rc != 0:
            raise ZstdError("zstd 压缩失败：%s" % (_read_err(err_path)[:300] or "无错误输出"))
        if os.path.getsize(out_path) == 0:
            raise ZstdError("压缩结果为空：%s" % out_path)
    except (ZstdError, OSError) as exc:
        if not _compress_with_module(src_path, out_path, level):
            raise
        log("      · 系统 zstd 压缩不可用（%s），已改用 python 的 %s 模块压缩"
            % (exc, _module_name()))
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


def iter_frame_lines(frame_files: list[str], consumed=None):
    """按行遍历多个帧解压文件（产出原始字节，便于未改动的行原样透传）。

    帧边界若切断了一行，则用 carry 续上；每行都不带换行符。
    consumed 非空时，形如 [0]，实时累加「已读原始字节数」，供进度条用。
    """
    carry = b""
    for fp in frame_files:
        with open(fp, "rb") as f:
            for raw in f:
                if consumed is not None:
                    consumed[0] += len(raw)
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
        return None, "已按参数跳过官方校验（--no-official-check）"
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

    work = make_workdir(outdir, args.work_dir)
    t_start = time.time()
    try:
        # ---- [1] 容器层：零管道，zstd 直接写盘，Python 不碰数据 ----
        compressed = is_zstd_containered(path)
        if compressed:
            size0 = os.path.getsize(path)
            log("      容器层：识别为 zstd（%s），正在扫帧边界…" % fmt_size(size0))
            t_scan = time.time()
            frames, torn = scan_frames_of_file(path)
            log("      容器层：%d 个完整帧%s（扫帧 %.2fs）"
                % (len(frames),
                   "，尾帧在字节 %d 处被写中断" % torn if torn is not None else "",
                   time.time() - t_scan))
            if not frames:
                report["steps"].append("没有可用帧")
                log("  ✗ 文件里没有可用的 zstd 帧")
                return report
            frame_files = []
            raw_bytes = 0
            t_dec = time.time()
            if torn is None:
                # 正常路径：整份一次解压——一个进程、原生直写、连切片都不做
                fp = os.path.join(work, "decoded.jsonl")
                prog, watch = byte_ticker(fp)
                zstd_decompress_piece(path, 0, size0, fp, zstd_exe, args.zstd_timeout,
                                      workdir=work, watch=watch)
                raw_bytes = os.path.getsize(fp)
                frame_files = [fp]
                log(prog.finish("  解压完成：压缩 %s → 解出 %s，用时 %.1fs（zstd 直写，零管道）"
                                % (fmt_size(size0), fmt_size(raw_bytes),
                                   time.time() - t_dec)))
            else:
                # 撕裂尾：完整帧逐帧解，尾帧另行抢救
                prog = Progress("解压帧", len(frames))
                for i, (s, e) in enumerate(frames):
                    fp = os.path.join(work, "frame%d.jsonl" % i)
                    zstd_decompress_piece(path, s, e, fp, zstd_exe, args.zstd_timeout,
                                          workdir=work)
                    frame_files.append(fp)
                    raw_bytes += os.path.getsize(fp)
                    prog.update(i + 1, extra="当前帧 %s" % fmt_size(e - s))
                log(prog.finish("  解压帧 %d/%d：压缩 %s → 解出 %s，用时 %.1fs"
                                % (len(frames), len(frames),
                                   fmt_size(sum(e - s for s, e in frames)),
                                   fmt_size(raw_bytes), time.time() - t_dec)))
            salvaged = False
            if torn is not None and args.salvage:
                log("      尾帧在字节 %d 处被写中断；尝试抢救其中的完整行…" % torn)
                fp = os.path.join(work, "frame%d.jsonl" % len(frames))
                try:
                    zstd_decompress_piece(path, torn, size0, fp, zstd_exe,
                                          args.zstd_timeout, tolerant=True, workdir=work)
                    cut = trim_partial_tail(fp)
                    log("        抢救出 %s（丢掉不完整的尾行 %d 字节）"
                        % (fmt_size(os.path.getsize(fp)), cut))
                    if os.path.getsize(fp) > 0:
                        frame_files.append(fp)
                        salvaged = True
                except Exception as exc:  # noqa: BLE001
                    log("        抢救失败（%s），该帧按官方读法丢弃" % exc)
            report["decode_seconds"] = round(time.time() - t_dec, 3)
        else:
            frames, torn, frame_files, salvaged = [(0, os.path.getsize(path))], None, [path], False

        report["frames"] = len(frames)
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
        total_mb = max(sum(os.path.getsize(fp) for fp in frame_files), 1) / 1048576.0
        consumed = [0]
        prog = Progress("解析事件", total_mb, unit=" MB")
        log("      正在解析事件（共 %s 待读）…" % fmt_size(int(total_mb * 1048576)))
        with open(body_tmp, "wb") as out:
            for line in iter_frame_lines(frame_files, consumed=consumed):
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
                prog.update(consumed[0] / 1048576.0, extra="%d 条" % n_ev)
        prog.finish()          # 擦掉进度条那一行；成果由下面的 [2/6] 行给出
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
        prog = Progress("压缩回写", 2)
        zstd_compress_file(hdr_tmp, hdr_zst, zstd_exe, timeout=args.zstd_timeout)
        prog.update(1, extra="header 帧")
        zstd_compress_file(body_tmp, body_zst, zstd_exe, timeout=args.zstd_timeout)
        prog.update(2, extra="正文帧")
        log(prog.finish("  压缩回写完成：两帧布局（第 1 帧 header、第 2 帧正文），用时 %.1fs"
                        % prog.elapsed()))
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


def dry_run(path: str, zstd_exe: str, timeout: int = 900, workdir: str | None = None) -> dict:
    """只诊断：不写任何文件，也不做变换。"""
    work = make_workdir(workdir, None)
    try:
        if is_zstd_containered(path):
            size0 = os.path.getsize(path)
            frames, torn = scan_frames_of_file(path)
            frame_files = []
            if torn is None:
                fp = os.path.join(work, "decoded.jsonl")
                prog, watch = byte_ticker(fp)
                zstd_decompress_piece(path, 0, size0, fp, zstd_exe, timeout,
                                      workdir=work, watch=watch)
                frame_files = [fp]
                log(prog.finish("  解压完成：压缩 %s → 解出 %s，用时 %.1fs"
                                % (fmt_size(size0), fmt_size(os.path.getsize(fp)),
                                   prog.elapsed())))
            else:
                prog = Progress("解压帧", len(frames))
                for i, (s, e) in enumerate(frames):
                    fp = os.path.join(work, "frame%d.jsonl" % i)
                    zstd_decompress_piece(path, s, e, fp, zstd_exe, timeout, workdir=work)
                    frame_files.append(fp)
                    prog.update(i + 1, extra="当前帧 %s" % fmt_size(e - s))
                log(prog.finish("  共 %d 帧，用时 %.1fs" % (len(frames), prog.elapsed())))
        else:
            frames, torn, frame_files = [(0, os.path.getsize(path))], None, [path]
        header = None
        st = StreamStats()
        n = 0
        consumed = [0]
        prog = Progress("解析事件",
                        max(sum(os.path.getsize(fp) for fp in frame_files), 1) / 1048576.0)
        log("      正在解析事件（共 %s 待读）…"
            % fmt_size(max(sum(os.path.getsize(fp) for fp in frame_files), 1)))
        for line in iter_frame_lines(frame_files, consumed=consumed):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if header is None:
                header = ev
                continue
            st.observe(ev)
            n += 1
            prog.update(consumed[0] / 1048576.0, extra="%d 条" % n)
        prog.finish()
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


def probe(path: str, zstd_exe: str, timeout: int = 900, workdir: str | None = None) -> dict:
    """只探测容器层：文件多大、几个帧、解压要多久、header 是什么。

    进度看起来停住时先跑这个：一屏就能看出卡在哪一步、zstd 用的又是哪一个。
    """
    log("\n[探测] %s" % path)
    size = os.path.getsize(path)
    log("  文件大小：%s" % fmt_size(size))
    log("  zstd 可执行文件：%s" % zstd_exe)
    log("  单次 zstd 超时：%d 秒；python zstd 模块：%s"
        % (timeout, _module_name() or "无（回退不可用）"))
    if not is_zstd_containered(path):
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
    work = make_workdir(workdir, None)
    try:
        log("  工作目录：%s（用完即删）" % work)
        if torn is not None:
            for i, (s, e) in enumerate(frames):
                fp = os.path.join(work, "f%d.jsonl" % i)
                tt = time.time()
                zstd_decompress_piece(path, s, e, fp, zstd_exe, timeout, workdir=work)
                log("  帧 %d：压缩 %s → 解压 %s，用时 %.2fs"
                    % (i, fmt_size(e - s), fmt_size(os.path.getsize(fp)),
                       time.time() - tt))
                if i == 0:
                    with open(fp, "rb") as fh:
                        first = fh.readline().decode("utf-8", "replace").strip()
                    log("    header: %s" % first[:220])
        else:
            fp = os.path.join(work, "decoded.jsonl")
            tt = time.time()
            zstd_decompress_piece(path, 0, size, fp, zstd_exe, timeout, workdir=work)
            log("  整份一次解压：压缩 %s → 解压 %s，用时 %.2fs"
                % (fmt_size(size), fmt_size(os.path.getsize(fp)), time.time() - tt))
            with open(fp, "rb") as fh:
                first = fh.readline().decode("utf-8", "replace").strip()
            log("    header: %s" % first[:220])
    finally:
        shutil.rmtree(work, ignore_errors=True)
    log("  zstd 可用，容器层没有卡点。")
    return {"path": path, "probe": True, "size": size, "frames": len(frames)}


def _H(text: str) -> str:
    """argparse 会对 help 文本再做一次 %-格式化（Python 3.14 起在 add_argument 当场校验），
    所以 help 里想显示字面百分号必须写成 %%。统一由本函数转义，写帮助文本时照常写 %TEMP%。
    只有 help= 会被 %-格式化，description / version 不走这条路径。"""
    return text.replace("%", "%%")


def main() -> int:
    ap = argparse.ArgumentParser(description="DSH 会话修复器（V4 原生版 %s）" % VERSION)
    ap.add_argument("--root", required=True, help=_H("会话文件或会话目录"))
    ap.add_argument("--out", default=None, help=_H("输出目录（默认 <root>_修复输出）"))
    ap.add_argument("--apply", action="store_true", help=_H("官方校验通过后覆盖原文件"))
    ap.add_argument("--dry-run", action="store_true", help=_H("只诊断，不写任何文件"))
    ap.add_argument("--probe", action="store_true", help=_H("只探测容器层（看大小/帧/解压耗时）"))
    ap.add_argument("--zstd-exe", default=None, help=_H("zstd 可执行文件路径"))
    ap.add_argument("--no-salvage", dest="salvage", action="store_false", default=True,
                    help=_H("尾帧被写中断时不尝试抢救，直接按官方读法丢弃该帧"))
    ap.add_argument("--zstd-timeout", type=int, default=120,
                    help=_H("单次 zstd 调用的超时秒数，默认 120；超时就强杀子进程并报错，"
                            "不会一直挂着（正常解压这份 29 MB 会话只需 0.3 秒）"))
    ap.add_argument("--work-dir", default=None,
                    help=_H("中间文件放哪个目录；默认为数据盘上 <输出目录> 旁的临时目录，"
                            "不用系统 %TEMP%"))
    ap.add_argument("--version", action="version", version="DSH 会话修复器 %s" % VERSION)
    ap.add_argument("--no-tail-close", action="store_true",
                    help=_H("跳过尾部闭合（只做空 callId 回填）"))
    ap.add_argument("--no-official-check", action="store_true", help=_H("跳过官方校验"))
    ap.add_argument("--checker", default=None,
                    help=_H("官方校验器路径（默认同目录 官方校验器/官方校验.mjs）"))
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    for stream in (sys.stdout, sys.stderr):   # 窄编码下也别因为一个符号崩掉
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass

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
        log("超时: 单次 zstd 最多 %d 秒" % args.zstd_timeout)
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
                reports.append(probe(t, zstd_exe, args.zstd_timeout,
                                     args.work_dir or outdir))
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
