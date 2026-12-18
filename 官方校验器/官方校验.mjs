/**
 * DSH 会话 V4 官方校验器
 *
 * 与旧版「最新版校验器」的区别：直接用 npm 上发布的首方包
 *   @deepseek-ai/dsh-session-format-catalog  （把 v0..v4 全部编解码器与迁移边装好）
 *   @deepseek-ai/dsh-session                  （事件词表 + 已安装语义校验）
 * 因此不再需要手写 stub-util / stub-v2to3 —— 那两个位置对应的
 *   @deepseek-ai/dsh-util-values
 *   @deepseek-ai/dsh-session-format-v2-to-v3
 * 都是已发布包，装进来即可。
 *
 * 用法：
 *   node 官方校验.mjs <session.vN.jsonl.zstd | session.vN.jsonl> [--json] [--quiet]
 *        [--win32-paths auto|on|off]
 *
 * 规则来源：随已装的 @deepseek-ai/* 版本而变。报告首行会打印实际生效的版本，
 *   实测 0.2.3-alpha.3 与 0.3.0-rc.4 两代都能跑（V4 的格式版本号始终是 4）。
 *
 * 退出码：0 = PASS，1 = FAIL，2 = 用法/IO 错误
 */

import { readFileSync, mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import { basename, join } from 'node:path'
import { tmpdir } from 'node:os'
import { spawnSync } from 'node:child_process'
import * as nodeZlib from 'node:zlib'
import { isAbsolute as isAbsoluteNative, win32 as pathWin32 } from 'node:path'

// Node 23+ 自带 zstd；低版本揣退到命令行 zstd。
const zlibZstd = typeof nodeZlib.zstdDecompressSync === 'function' ? nodeZlib.zstdDecompressSync : null

function zstdCli() {
  for (const c of [process.env.ZSTD_EXE, 'zstd',
                   join(import.meta.dirname ?? '.', 'zstd-v1.5.7-win64', 'zstd.exe'),
                   join(import.meta.dirname ?? '.', 'zstd', 'zstd')]) {
    if (!c) continue
    const r = spawnSync(c, ['--version'], { encoding: 'utf8' })
    if (r.status === 0) return c
  }
  return null
}

function decompressFrame(bytes) {
  if (zlibZstd) return zlibZstd(bytes)
  const exe = zstdCli()
  if (!exe) {
    throw new Error('本机 Node 没有内置 zstd（需 Node 23+），也未找到命令行 zstd；'
      + '请升级 Node，或把 zstd 放到本目录 / 设置环境变量 ZSTD_EXE')
  }
  const dir = mkdtempSync(join(tmpdir(), 'dshchk-'))
  try {
    const p = join(dir, 'frame.zst')
    writeFileSync(p, bytes)
    const r = spawnSync(exe, ['-d', '-f', '-c', p], { maxBuffer: 1 << 30 })
    if (r.status !== 0) throw new Error('zstd 解压失败: ' + String(r.stderr).slice(0, 200))
    return r.stdout
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
}
import { sessionFormatCatalog } from '@deepseek-ai/dsh-session-format-catalog'
import {
  KNOWN_SESSION_EVENT_TYPES,
  interruptedTurnClosers,
} from '@deepseek-ai/dsh-session'

/**
 * 探测实际生效的官方包版本。
 *
 * 校验规则本身就在首方包里（入口、词表、迁移边），所以报告必须写清这次是拿
 * 哪一版规则判的，PASS/FAIL 才可复核。探测失败只影响这一行信息输出。
 */
const OFFICIAL_PACKAGES = ['@deepseek-ai/dsh-session', '@deepseek-ai/dsh-session-format-catalog']

function installedVersion(name) {
  const probes = [
    () => createRequire(import.meta.url).resolve(`${name}/package.json`),
    () => fileURLToPath(import.meta.resolve(`${name}/package.json`)),
  ]
  for (const probe of probes) {
    try {
      const json = JSON.parse(readFileSync(probe(), 'utf8'))
      if (typeof json.version === 'string') return json.version
    } catch { /* 换下一种探测方式 */ }
  }
  return null
}

function officialChain() {
  const out = {}
  for (const name of OFFICIAL_PACKAGES) out[name] = installedVersion(name) ?? '未安装或不可读'
  return out
}

const ZSTD_MAGIC = 0xfd2fb528

/** 拆解 .jsonl.zstd 的帧拼接；末帧撕裂时返回 tornStart。 */
function scanZstdFrames(buffer) {
  const frames = []
  let offset = 0
  while (offset < buffer.length) {
    const start = offset
    if (buffer.length - offset < 4 || buffer.readUInt32LE(offset) !== ZSTD_MAGIC) {
      return { frames, tornStart: start }
    }
    offset += 4
    const descriptor = buffer.readUInt8(offset)
    offset += 1
    if ((descriptor & 0x18) !== 0) throw new Error(`zstd frame header carries reserved bits at byte ${start}`)
    const contentSizeFlag = descriptor >>> 6
    const singleSegment = (descriptor & 0x20) !== 0
    const checksum = (descriptor & 0x04) !== 0
    const dictionaryFlag = descriptor & 0x03
    const dictionaryBytes = dictionaryFlag === 3 ? 4 : dictionaryFlag
    const contentSizeBytes = contentSizeFlag === 0 ? (singleSegment ? 1 : 0) : 1 << contentSizeFlag
    offset += (singleSegment ? 0 : 1) + dictionaryBytes + contentSizeBytes
    for (;;) {
      if (buffer.length - offset < 3) return { frames, tornStart: start }
      const blockHeader = buffer.readUIntLE(offset, 3)
      offset += 3
      const lastBlock = (blockHeader & 1) !== 0
      const blockType = (blockHeader >>> 1) & 0x03
      const blockSize = blockHeader >>> 3
      if (blockType === 0x03) throw new Error(`zstd frame uses reserved block type at byte ${offset - 3}`)
      const payloadBytes = blockType === 0x01 ? 1 : blockSize
      if (buffer.length - offset < payloadBytes) return { frames, tornStart: start }
      offset += payloadBytes
      if (lastBlock) break
    }
    if (checksum) {
      if (buffer.length - offset < 4) return { frames, tornStart: start }
      offset += 4
    }
    frames.push({ start, end: offset })
  }
  return { frames }
}

/** 文件名里的版本号，例如 session.v4.jsonl.zstd -> 4 */
function versionFromFilename(name) {
  const m = /\.v(\d+)\.jsonl(?:\.zstd)?$/.exec(name)
  return m ? Number(m[1]) : undefined
}

function looksWindows(p) {
  return typeof p === 'string' && /^[A-Za-z]:[\\/]/.test(p)
}

function main() {
  const argv = process.argv.slice(2)
  const path = argv.find(a => !a.startsWith('--'))
  const flag = (name, def) => {
    const i = argv.indexOf(`--${name}`)
    return i === -1 ? def : (argv[i + 1]?.startsWith('--') ? true : argv[i + 1])
  }
  const asJson = argv.includes('--json')
  const quiet = argv.includes('--quiet')
  const win32Mode = flag('win32-paths', 'auto')

  const log = (...a) => { if (!quiet && !asJson) console.log(...a) }
  const result = { file: path, layers: [], pass: false, notes: [], official: officialChain() }

  if (!path) {
    console.error('用法: node 官方校验.mjs <session.vN.jsonl.zstd|session.vN.jsonl> [--json] [--quiet] [--win32-paths auto|on|off]')
    process.exit(2)
  }

  let bytes
  try {
    bytes = readFileSync(path)
  } catch (e) {
    console.error(`无法读取文件: ${e.message}`)
    process.exit(2)
  }

  log(`官方链路: ${Object.entries(result.official).map(([k, v]) => `${k}@${v}`).join('  ')}`)

  // ---- L1 容器层 ----
  // 按文件头魔数判定，而不是扩展名：DSH 的两帧布局、被改名成 .zst/.bin 的会话都是
  // 合法 zstd 容器，只看扩展名会把它们误当未压缩文本，从而报出假的 header 不是合法 JSON。
  const isZstd = bytes.length >= 4 && bytes.readUInt32LE(0) === ZSTD_MAGIC
  let text
  if (isZstd) {
    let scan
    try {
      scan = scanZstdFrames(bytes)
    } catch (e) {
      result.layers.push({ layer: 'L1 容器层', pass: false, detail: e.message })
      return finish(result, asJson, quiet)
    }
    const parts = []
    scan.frames.forEach((f, i) => {
      try {
        parts.push(decompressFrame(bytes.subarray(f.start, f.end)))
      } catch (e) {
        throw new Error(`第 ${i + 1} 个 zstd 帧解压失败: ${e.message}`)
      }
    })
    if (scan.tornStart !== undefined) {
      result.notes.push(`末帧在字节 ${scan.tornStart} 处撕裂；已按官方做法只取完整帧，撕裂字节应被写句柄截掉`)
    }
    text = Buffer.concat(parts).toString('utf8')
    result.frames = scan.frames.length
    log(`L1 容器层: ${scan.frames.length} 个 zstd 帧${scan.tornStart !== undefined ? '（末帧撕裂）' : ''}`)
  } else {
    text = bytes.toString('utf8')
    result.frames = 1
    const zstdNamed = /\.zst(d)?$/.test(path)
    log(`L1 容器层: 未压缩 .jsonl${zstdNamed ? '（扩展名是 zstd 系，但文件头不是 zstd 魔数）' : ''}`)
  }

  const lines = text.split('\n').filter(l => l !== '')
  if (lines.length === 0) {
    result.layers.push({ layer: 'L1 容器层', pass: false, detail: '没有任何 JSONL 行' })
    return finish(result, asJson, quiet)
  }

  // ---- L2 头部层 ----
  let header
  try {
    header = JSON.parse(lines[0])
  } catch (e) {
    result.layers.push({ layer: 'L2 头部层', pass: false, detail: `header 不是合法 JSON: ${e.message}` })
    return finish(result, asJson, quiet)
  }
  const nameVersion = versionFromFilename(basename(path))
  if (nameVersion !== undefined && nameVersion !== header.version) {
    result.layers.push({
      layer: 'L2 头部层', pass: false,
      detail: `文件名标明 v${nameVersion}，但 header 是 v${header.version}`,
    })
    return finish(result, asJson, quiet)
  }

  // 平台无关性：cwd 的绝对性断言用的是 node:path 的平台语义。
  // Windows 生成的会话（cwd = D:\...）在非 Windows 上会被误判为"非绝对路径"，
  // 这里按需把 cwd 归一化成等价的 POSIX 绝对路径后再校验，并明确记录。
  let cwdNormalized = false
  const normalizeWindowsPath = p => `/${p[0].toLowerCase()}${p.slice(2).replace(/\\/g, '/')}`
  const win32Mode2 = win32Mode === true ? 'on' : win32Mode
  if (header.cwd !== undefined && looksWindows(header.cwd)) {
    const hostRejectsIt = !isAbsoluteNative(header.cwd)
    if (win32Mode2 === 'on' || (win32Mode2 === 'auto' && hostRejectsIt)) {
      const fixed = normalizeWindowsPath(header.cwd)
      result.notes.push(`cwd="${header.cwd}" 是 Windows 绝对路径；本机路径语义不接受它，已等价归一化为 "${fixed}" 后再校验（官方绝对性断言依赖运行平台，此差异来自跨平台而非文件本身）`)
      header.cwd = fixed
      cwdNormalized = true
    }
  }
  result.cwdNormalized = cwdNormalized
  result.header = { version: header.version, id: header.id, cwd: header.cwd, isSeeded: header.isSeeded }
  log(`L2 头部层: v${header.version} id=${header.id} cwd=${header.cwd}`)

  const rows = []
  let badRows = 0
  for (let i = 1; i < lines.length; i += 1) {
    try {
      rows.push(JSON.parse(lines[i]))
    } catch {
      badRows += 1
    }
  }
  if (badRows) result.notes.push(`${badRows} 行 JSON 解析失败（撕裂尾部），已跳过`)
  result.rows = rows.length
  log(`   事件行数: ${rows.length}`)

  // ---- L3/L4/L5：逐行准入 + 迁移 + 还原（含已安装语义校验） ----
  let artifact
  try {
    const restore = sessionFormatCatalog.createRestore(header, { recovery: 'strict', validation: 'current' })
    for (const row of rows) restore.decodeRow(row)
    artifact = restore.finish()
  } catch (e) {
    result.layers.push({ layer: 'L3/L4/L5 还原层', pass: false, detail: e?.message ?? String(e) })
    return finish(result, asJson, quiet)
  }
  result.layers.push({ layer: 'L3 行准入层', pass: true, detail: `${rows.length} 行全部通过` })
  result.layers.push({ layer: 'L4 迁移层', pass: true, detail: `stored v${header.version} => current v${header.version}` })
  result.layers.push({ layer: 'L5 还原层', pass: true, detail: '关系校验与已安装语义校验全部通过' })
  log('L3 行准入层: PASS')
  log('L4 迁移层:   PASS')
  log('L5 还原层:   PASS')

  const events = artifact.events
  const types = new Map()
  for (const e of events) types.set(e.type, (types.get(e.type) ?? 0) + 1)
  const unknown = [...types.keys()].filter(t => !KNOWN_SESSION_EVENT_TYPES.has(t))
  result.eventCount = events.length
  result.inheritedEventCount = artifact.inheritedEventCount
  result.eventTypes = Object.fromEntries([...types].sort((a, b) => b[1] - a[1]))

  // 官方读法（dsh-session/src/surface.ts）：类型不在词表内、但事件带 ignorable:true 时，
  // 属于下游插件写入的可忽略记录，官方允许保留并安全跳过——这不是格式错误。
  // 只有"不在词表内 且 没有 ignorable 标记"的类型才是真违规：官方会拒绝解释该日志。
  const ignoredPluginTypes = new Map()
  const offendingTypes = new Map()
  const offendingSeqs = []
  for (const e of events) {
    if (KNOWN_SESSION_EVENT_TYPES.has(e.type)) continue
    if (e.ignorable === true) {
      ignoredPluginTypes.set(e.type, (ignoredPluginTypes.get(e.type) ?? 0) + 1)
      continue
    }
    offendingTypes.set(e.type, (offendingTypes.get(e.type) ?? 0) + 1)
    if (offendingSeqs.length < 10) offendingSeqs.push(e.seq)
  }
  result.unknownEventTypes = unknown
  result.pluginEventTypes = Object.fromEntries(ignoredPluginTypes)

  if (offendingTypes.size) {
    result.layers.push({
      layer: '事件词表', pass: false,
      detail: `词表外且未标 ignorable 的事件类型: ${[...offendingTypes.keys()].join(', ')}`
        + `（首现 seq ${offendingSeqs.join(', ')}）`,
    })
    return finish(result, asJson, quiet)
  }
  if (ignoredPluginTypes.size) {
    const summary = [...ignoredPluginTypes].map(([t, n]) => `${t}×${n}`).join(', ')
    result.layers.push({
      layer: '事件词表', pass: true,
      detail: `${types.size - ignoredPluginTypes.size} 种类型在官方词表内；${ignoredPluginTypes.size} 种下游插件事件带 ignorable 标记，按官方规则安全忽略（${summary}）`,
    })
    result.notes.push('插件事件靠事件自带 ignorable:true 与官方兼容（官方 known-event-types.ts 注释写明：下游插件事件本就按设计不在词表内），不是会话损坏')
  } else {
    result.layers.push({ layer: '事件词表', pass: true, detail: `全部 ${types.size} 种类型都在官方 KNOWN_SESSION_EVENT_TYPES 内` })
  }
  log(`   事件词表: ${types.size} 种类型，其中 ${ignoredPluginTypes.size} 种为 ignorable 插件事件（官方按可忽略处理）`)

  // ---- 结构诊断 ----
  const calls = new Map()
  const results = new Map()
  for (const e of events) {
    if (e.type === 'tool/call') calls.set(e.data.callId, (calls.get(e.data.callId) ?? 0) + 1)
    else if (e.type === 'tool/result') {
      const id = e.data.message.source.callId
      results.set(id, (results.get(id) ?? 0) + 1)
    }
  }
  let openTurn = null
  let openStep = null
  for (const e of events) {
    if (e.type === 'turn/start') { openTurn = e.data.turn; openStep = null }
    else if (e.type === 'turn/end') { openTurn = null; openStep = null }
    else if (e.type === 'step/start') openStep = e.data.step
    else if (e.type === 'step/end') openStep = null
  }
  const closers = interruptedTurnClosers(events)
  result.structure = {
    openTurn, openStep,
    callsWithoutResult: [...calls.keys()].filter(k => !results.has(k)),
    resultsWithoutCall: [...results.keys()].filter(k => !calls.has(k)),
    callsWithTwoResults: [...results.values()].filter(v => v > 1).length,
    emptyToolNameSeqs: events.filter(e => e.type === 'tool/call' && !e.data.name).map(e => e.seq),
  }
  result.officialTailClosers = closers.map(c => ({ type: c.type, seq: c.seq }))
  if (openTurn !== null) {
    log(`   结构: 未闭合 turn=${openTurn} step=${openStep}；官方规则会追加 ${closers.length} 条收尾事件`)
  } else {
    log('   结构: 轮次/步骤已闭合')
  }
  if (result.structure.emptyToolNameSeqs.length) {
    log(`   注意: ${result.structure.emptyToolNameSeqs.length} 条 tool/call 的 name 为空（seq ${result.structure.emptyToolNameSeqs.join(', ')}）`)
  }

  result.pass = true
  return finish(result, asJson, quiet)
}

function finish(result, asJson, quiet) {
  if (asJson) {
    console.log(JSON.stringify(result, null, 2))
  } else if (!quiet) {
    console.log('')
    for (const l of result.layers) console.log(`  ${l.pass ? '✅' : '✗'} ${l.layer}: ${l.detail}`)
    for (const n of result.notes) console.log(`  · ${n}`)
    console.log(`\n结论: ${result.pass ? 'PASS' : 'FAIL'}`)
  }
  process.exit(result.pass ? 0 : 1)
}

main()
