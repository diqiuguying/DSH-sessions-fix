# DSH 会话修复器 · V4 原生版

面向 **V4 会话日志**（`session.v4.jsonl.zstd`）的修复 + 校验工具组。
不夹带 v3 → v4 格式迁移，迁移交给 DSH 自己做。

```
DSH_V4修复工具/
├─ 会话修复器.py              主体工具（V4 原生修复）
├─ 官方校验器/
│  ├─ 官方校验.mjs            官方链路校验器（基于已发布的首方 npm 包）
│  └─ package.json            依赖清单（2 个首方包 + 其传递依赖共 40 个）
└─ 使用说明.md
```

**首次使用先装校验器依赖**（一次性，约 30 秒）：

```bash
cd 官方校验器
npm install
```

> 依赖里含平台专属二进制，所以不随包分发 `node_modules`，请在本机装一次。
> 不联网的环境可以只跑修复（加 `--no-official-check`），此时校验器不参与。

---

## 一、它修什么

| 编号 | 症状 | 依据 | 做法 |
|---|---|---|---|
| 修复 A | `assistant/message` 里 tool-call 块 id 为空，连带 `tool/call` 的 `callId`、`tool/result` 的 `callId` 都是空串 | 官方校验器会硬报 `tool call id requires a nonempty string` | 生成确定性 id `call_recovered_<seq>_<idx>`，把消息块、内嵌 stream、tool/call、tool/result 四处贯通改名 |
| 修复 B | 日志尾部停在一个没关掉的 turn / step 里，且有「记了调用没有结果」的 tool/call | 官方 `@deepseek-ai/dsh-session/src/repair.ts` 的 `interruptedTurnClosers()` | 逐条复刻官方合成事件：先补未配对调用的错误结果，再补 `step/end`，最后补 `turn/end`；seq 顺延，time 复用最后一条真实事件 |

## 二、它不修什么（只报告，绝不猜测性改写）

- **`tool/call` 的 `name` 为空**：官方校验器接受（实测把全部 name 清空仍 PASS），且原始工具名已无法从日志里确证，猜名会污染历史。
- **同一 callId 出现「append 型 + replace 型」两条 `tool/result`**：这是 DSH 上下文压缩（compaction）的正常产物，官方校验通过。
- **跨平台差异**：Windows 生成的会话在 Linux 上校验会报 `cwd must be absolute`，属平台语义差异，不动文件（本工具链会自动等价归一化后再校验，并明确记在报告里）。

## 三、环境要求

- Python 3.9+（只用标准库）
- 系统原生 **zstd** 可执行文件（本工具只拿它做「拼帧」读写，自己不认识压缩算法）
  - Windows：沿用旧包里的 `zstd-v1.5.7-win64\zstd.exe`，放进本目录同级即可
  - 或显式指定：`--zstd-exe <路径>`；也可用环境变量 `ZSTD_EXE`
- Node **23+**（校验器用得到内置 zstd 解压）；低版本会退回调用命令行 zstd，所以装了 zstd 也能跑

## 四、用法

### 1. 先出诊断报告（不动文件）

```bash
python 会话修复器.py --root "<会话文件或会话目录>" --dry-run
```

### 2. 出修复副本（默认，不碰原文件）

```bash
python 会话修复器.py --root "<会话文件或会话目录>" --out "<输出目录>"
```

### 3. 确认无误后覆盖原文件

```bash
python 会话修复器.py --root "<会话目录>" --out "<输出目录>" --apply
```

**顺序很重要**：先退出 DSH → 备份放到 `.dsh` 之外 → 再跑 `--apply`。

其他开关：

| 开关 | 作用 |
|---|---|
| `--no-tail-close` | 只做空 callId 回填，不补尾部收尾事件 |
| `--no-official-check` | 跳过官方校验 |
| `--checker <路径>` | 指定校验器入口，默认 `官方校验器/官方校验.mjs` |
| `-v` | 打印官方校验器完整输出 |

### 4. 单独校验（不修复）

```bash
cd 官方校验器
node 官方校验.mjs "<某会话文件>"            # 人读格式
node 官方校验.mjs "<某会话文件>" --json     # 机器可读
```

退出码：`0` = PASS，`1` = FAIL，`2` = 用法/IO 错误。

## 五、输出结构

```
<输出目录>/
├─ original/<会话名>/<原文件>      原文件备份（不覆盖已有备份）
├─ repaired/<会话名>/<修复副本>    修复后副本（保持官方两帧布局）
└─ 修复报告.json                   逐会话的诊断 / 修复 / 官方校验结果
```

修复副本**始终**是官方布局：第 1 个 zstd 帧里只有 header 一行，其余行在后续帧里。

## 六、自检结论（本工具发布前实测）

| 项目 | 方法 | 结果 |
|---|---|---|
| 尾部收尾逻辑与官方是否一致 | 400 组随机合成日志（含未闭合 turn/step、started/not-started 调用、replace 型结果、乱序 step）逐字节比对官方 `interruptedTurnClosers` | **400/400 完全一致** |
| 修复 A 往返 | 把真实会话里已补好的 5 个 `call_recovered_*` 全部还原成空串，再跑修复 | 5 个 id 全部**原样重建**，结果与已知良好副本**逐字节一致** |
| 幂等性 | 对修复结果再跑一次修复 | 0 处新增修改，官方校验仍 PASS |
| 不改多余内容 | 对比修复前后解压字节 | 修复后**以原文件为前缀**，只多出追加的 3 行 |
| 尾帧撕裂 | 截断到帧中间 | 正确识别「尾帧在第 180 字节被写中断」，丢弃残帧，自检不过时**放弃写回** |
| 内存占用 | 30MB / 25 万行真实会话全流程 | 峰值常驻 **95 MB**（全程流式，不把事件读进内存） |

## 七、关于「最新版校验器.zip 里没有 stub-util / stub-v2to3」

不是丢文件，是**结构换了**。

- 旧包里的 `stub-util`、`stub-v2to3` 是手写的**临时替身**，分别对应真实包
  `@deepseek-ai/dsh-util-values` 与 `@deepseek-ai/dsh-session-format-v2-to-v3`；
  旧包靠它们绕开「没有依赖」的问题。
- 最新版源码的 import 直接写真包名，所以自然没有 stub 目录。
- 但那个 zip 里只有两个包的 `src/`（`session-format`、`session-format-v3-to-v4`），
  **连入口脚本都没有**，并且还缺 14 个 `@deepseek-ai/*` 依赖。

本工具的做法：直接装**已发布的首方包**（`@deepseek-ai/dsh-session-format-catalog` +
`@deepseek-ai/dsh-session`，版本 `0.2.3-alpha.3`），让包自己把 v0〜v4 全部编解码器和
迁移边装好 —— 既不需要 stub，也不需要 `node_modules` 里塞源码树。
在 `官方校验器/` 下执行 `npm install` 即可装齐（共 40 个包）。

## 八、已知边界

- 修复 A 只在「同一 step 内」向下贯通（与旧版行为一致）；跨 step 的空 id 不猜。
- 修复 B 写的是 `interrupted` 因由的收尾事件。若你希望保留「未闭合」状态、让 DSH 下次启动自己补，加 `--no-tail-close`。
- 官方语义校验依赖运行平台对「绝对路径」的判定，Windows 会话在 Linux 上校验时本工具会做等价归一化；**最准确的验收仍在 Windows 上跑一遍**。
