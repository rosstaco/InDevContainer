import { execFile } from 'node:child_process'
import {
  accessSync,
  constants,
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  realpathSync,
  renameSync,
  statSync,
  writeFileSync
} from 'node:fs'
import { homedir } from 'node:os'
import { basename, dirname, isAbsolute, join, resolve } from 'node:path'
import type { OrcaWorkerApi } from 'orca/worker'

type WorkspaceRow = {
  id: string
  kind: 'worktree' | 'folder'
  name: string
  project?: string | null
  projectId?: string | null
  path: string
  branch: string | null
  hostId: string | null
}

type ProjectRow = {
  id: string
  name: string
  kind: 'git' | 'folder'
  hostId: string | null
  path: string
  hidden?: boolean
}

type WorkspaceContext = {
  workspaceId?: string
  branch: string
  displayName: string
  terminals: Array<{ id: string; title?: string }>
}

type TunnelState = {
  pid?: number
  host_port?: number
  container_port?: number
  project_root?: string
  repo_path?: string
  env_name?: string
  server_version?: string
}

type FocusResolution = {
  ctx: WorkspaceContext | null
  focused: WorkspaceRow | null
  workspaces: WorkspaceRow[]
  remoteTunnel: TunnelState | null
  isRemote: boolean
}

type OrcaLauncher = 'cli' | 'vscode'

const STATUS_ITEM_ID = 'devcontainer'
const LAUNCHER_ITEM_ID = 'devcontainer-launcher'
const VERSION_ITEM_ID = 'devcontainer-version'
const VERSION_RE = /\b(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\b/

let hostVersionCache: { fetchedAt: number; version: string | null } | null = null
const containerVersionCache = new Map<string, { fetchedAt: number; version: string | null }>()

function parseVersionText(raw: string): string | null {
  const match = raw.trim().match(VERSION_RE)
  return match ? match[1] : null
}

function buildExecEnv(): NodeJS.ProcessEnv {
  const home = homedir()
  const extraPaths = [
    join(home, '.local', 'bin'),
    join(home, '.devcontainers', 'bin'),
    '/opt/homebrew/bin',
    '/usr/local/bin'
  ]
  const existing = (process.env.PATH ?? '').split(':').filter(Boolean)
  const merged = [...extraPaths, ...existing.filter((p) => !extraPaths.includes(p))]
  return { ...process.env, PATH: merged.join(':') }
}

function canonicalPath(p: string): string {
  const resolved = resolve(p)
  try {
    return realpathSync(resolved)
  } catch {
    return resolved
  }
}

function getOrcaConfigPath(): string {
  const base = process.env.XDG_CONFIG_HOME || join(homedir(), '.config')
  return join(base, 'idc', 'orca.json')
}

function readOrcaConfig(): { launchers?: Record<string, string> } {
  const cfgPath = getOrcaConfigPath()
  try {
    const raw = readFileSync(cfgPath, 'utf8')
    const parsed = JSON.parse(raw)
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      return parsed as { launchers?: Record<string, string> }
    }
  } catch {
    // missing or malformed config
  }
  return {}
}

function getLauncherPreference(hostRepoPath: string): OrcaLauncher {
  const repoKey = canonicalPath(resolveMainRepoRoot(hostRepoPath))
  const cfg = readOrcaConfig()
  const val = cfg.launchers?.[repoKey]
  return val === 'vscode' ? 'vscode' : 'cli'
}

function setLauncherPreference(hostRepoPath: string, launcher: OrcaLauncher): void {
  const repoKey = canonicalPath(resolveMainRepoRoot(hostRepoPath))
  const cfgPath = getOrcaConfigPath()
  const cfg = readOrcaConfig()
  const launchers =
    cfg.launchers && typeof cfg.launchers === 'object' && !Array.isArray(cfg.launchers)
      ? { ...cfg.launchers }
      : {}
  launchers[repoKey] = launcher
  const next = { ...cfg, launchers }
  mkdirSync(dirname(cfgPath), { recursive: true })
  const tmpPath = `${cfgPath}.tmp`
  writeFileSync(tmpPath, `${JSON.stringify(next, null, 2)}\n`, 'utf8')
  renameSync(tmpPath, cfgPath)
}

function launcherLabel(launcher: OrcaLauncher): string {
  return launcher === 'vscode' ? 'VS Code' : 'CLI'
}

function launcherDescription(launcher: OrcaLauncher): string {
  return launcher === 'vscode' ? 'VS Code (idc code)' : 'devcontainer up (CLI)'
}

function resolveIdcBin(): string {
  const override = process.env.IDC_BIN
  if (override) return override
  const candidates = [
    join(homedir(), '.local', 'bin', 'idc'),
    '/opt/homebrew/bin/idc',
    '/usr/local/bin/idc'
  ]
  for (const candidate of candidates) {
    try {
      accessSync(candidate, constants.X_OK)
      return candidate
    } catch {
      // try next candidate
    }
  }
  return 'idc'
}

function resolveOrcaBin(): string {
  const override = process.env.ORCA_BIN
  if (override) return override
  const candidates = [
    '/Applications/Orca.app/Contents/Resources/bin/orca',
    join(homedir(), '.local', 'bin', 'orca'),
    '/opt/homebrew/bin/orca',
    '/usr/local/bin/orca'
  ]
  for (const candidate of candidates) {
    try {
      accessSync(candidate, constants.X_OK)
      return candidate
    } catch {
      // try next candidate
    }
  }
  return 'orca'
}

function runExec(
  bin: string,
  args: string[],
  timeoutMs: number,
  signal?: AbortSignal
): Promise<{ stdout: string; stderr: string; exitCode: number }> {
  return new Promise((resolvePromise) => {
    const child = execFile(
      bin,
      args,
      {
        env: buildExecEnv(),
        timeout: timeoutMs,
        maxBuffer: 2 * 1024 * 1024,
        signal
      },
      (error, stdout, stderr) => {
        if (!error) {
          resolvePromise({ stdout, stderr, exitCode: 0 })
          return
        }
        const code = typeof error.code === 'number' ? error.code : 1
        resolvePromise({
          stdout: stdout ?? '',
          stderr: stderr || error.message,
          exitCode: code
        })
      }
    )
    child.stdin?.end()
  })
}

function runIdc(
  args: string[],
  signal?: AbortSignal
): Promise<{ stdout: string; stderr: string; exitCode: number }> {
  return runExec(resolveIdcBin(), args, 180_000, signal)
}

function runOrcaCli(
  args: string[],
  signal?: AbortSignal
): Promise<{ stdout: string; stderr: string; exitCode: number }> {
  return runExec(resolveOrcaBin(), args, 15_000, signal)
}

async function getHostOrcaVersion(
  options?: { force?: boolean; signal?: AbortSignal }
): Promise<string | null> {
  const now = Date.now()
  if (!options?.force && hostVersionCache && now - hostVersionCache.fetchedAt < 60_000) {
    return hostVersionCache.version
  }
  const res = await runOrcaCli(['--version'], options?.signal)
  const version =
    res.exitCode === 0 ? parseVersionText(res.stdout) || parseVersionText(res.stderr) : null
  hostVersionCache = { fetchedAt: now, version }
  return version
}

async function getContainerOrcaVersion(
  envName: string,
  options?: { force?: boolean; fallback?: string | null; signal?: AbortSignal }
): Promise<string | null> {
  const now = Date.now()
  const cached = containerVersionCache.get(envName)
  if (!options?.force && cached && now - cached.fetchedAt < 30_000) {
    return cached.version ?? options?.fallback ?? null
  }
  const res = await runOrcaCli(['--environment', envName, 'status', '--json'], options?.signal)
  let version: string | null = null
  if (res.exitCode === 0) {
    const parsed = parseJsonSafe<{
      ok?: boolean
      result?: { runtime?: { appVersion?: string } }
    }>(res.stdout)
    const raw = parsed?.result?.runtime?.appVersion
    if (typeof raw === 'string') {
      version = parseVersionText(raw)
    }
  }
  if (!version && options?.fallback) {
    version = parseVersionText(options.fallback)
  }
  containerVersionCache.set(envName, { fetchedAt: now, version })
  return version
}

function parseJsonSafe<T>(raw: string): T | null {
  try {
    return JSON.parse(raw) as T
  } catch {
    return null
  }
}

async function resolveRemoteWorktreeSelectors(
  envName: string,
  projectRoot: string,
  signal?: AbortSignal
): Promise<string[]> {
  const selectors = [`path:${projectRoot}`]
  const repoRes = await runOrcaCli(['--environment', envName, 'repo', 'list', '--json'], signal)
  if (repoRes.exitCode !== 0) return selectors
  const parsed = parseJsonSafe<{
    ok?: boolean
    result?: { repos?: Array<{ id?: string; path?: string; kind?: string }> }
  }>(repoRes.stdout)
  const match = parsed?.result?.repos?.find((r) => r.path === projectRoot)
  if (match?.id) {
    if (match.kind === 'folder') {
      selectors.push(`folder:${match.id}`)
    }
    selectors.push(`id:${match.id}::${projectRoot}`)
  }
  return selectors
}

async function revealPairedDevcontainerWorkspace(
  envName: string,
  projectRoot: string,
  log: (msg: string) => void,
  signal?: AbortSignal
): Promise<boolean> {
  const selectors = await resolveRemoteWorktreeSelectors(envName, projectRoot, signal)
  let handle: string | null = null

  for (const selector of selectors) {
    const listRes = await runOrcaCli(
      ['--environment', envName, 'terminal', 'list', '--worktree', selector, '--json'],
      signal
    )
    if (listRes.exitCode === 0) {
      const parsed = parseJsonSafe<{
        ok?: boolean
        result?: {
          terminals?: Array<{ handle?: string; connected?: boolean; exitCode?: number | null }>
        }
      }>(listRes.stdout)
      const existing = parsed?.result?.terminals?.find(
        (t) => typeof t.handle === 'string' && t.exitCode == null
      )
      if (existing?.handle) {
        handle = existing.handle
        break
      }
    }
  }

  if (!handle) {
    for (const selector of selectors) {
      const createRes = await runOrcaCli(
        [
          '--environment',
          envName,
          'terminal',
          'create',
          '--worktree',
          selector,
          '--title',
          'Devcontainer',
          '--json'
        ],
        signal
      )
      if (createRes.exitCode === 0) {
        const parsed = parseJsonSafe<{
          ok?: boolean
          result?: { terminal?: { handle?: string } }
        }>(createRes.stdout)
        if (parsed?.result?.terminal?.handle) {
          handle = parsed.result.terminal.handle
          break
        }
      }
    }
  }

  if (!handle) {
    log(`Could not find or create a terminal in paired environment '${envName}' for ${projectRoot}`)
    return false
  }

  const focusRes = await runOrcaCli(
    ['--environment', envName, 'terminal', 'focus', '--terminal', handle, '--json'],
    signal
  )
  if (focusRes.exitCode !== 0) {
    log(`terminal focus failed for '${envName}' (${handle}): ${focusRes.stderr.trim()}`)
    return false
  }
  const focused = parseJsonSafe<{
    ok?: boolean
    result?: { focus?: { navigated?: boolean } }
  }>(focusRes.stdout)
  return focused?.ok === true && focused?.result?.focus?.navigated === true
}

function resolveMainRepoRoot(workspacePath: string): string {
  const gitEntry = join(workspacePath, '.git')
  try {
    if (existsSync(gitEntry) && statSync(gitEntry).isFile()) {
      const content = readFileSync(gitEntry, 'utf8')
      const match = content.match(/^gitdir:\s*(.+)$/m)
      if (match) {
        const rawDir = match[1].trim()
        const resolved = isAbsolute(rawDir) ? rawDir : resolve(workspacePath, rawDir)
        // Standard git worktree path: <main-repo>/.git/worktrees/<name>
        if (basename(dirname(resolved)) === 'worktrees' && basename(dirname(dirname(resolved))) === '.git') {
          return dirname(dirname(dirname(resolved)))
        }
      }
    }
  } catch {
    // fall back to workspacePath
  }
  return workspacePath
}

function hasDevcontainerConfig(workspacePath: string): boolean {
  const candidates = [workspacePath, resolveMainRepoRoot(workspacePath)]
  for (const root of candidates) {
    if (
      existsSync(join(root, '.devcontainer', 'devcontainer.json')) ||
      existsSync(join(root, '.devcontainer.json'))
    ) {
      return true
    }
  }
  return false
}

function isRemoteRuntimeHost(hostId: string | null | undefined): boolean {
  return typeof hostId === 'string' && hostId.startsWith('runtime:')
}

function findMatchingRemoteWorkspace(
  workspaces: WorkspaceRow[],
  localWs: WorkspaceRow
): WorkspaceRow | undefined {
  const repoName = basename(resolveMainRepoRoot(localWs.path))
  const localProject = localWs.project ?? repoName
  return workspaces.find((ws) => {
    if (!isRemoteRuntimeHost(ws.hostId)) return false
    if (basename(ws.path) === repoName) return true
    if (ws.project && ws.project === localProject) return true
    return false
  })
}

function isProcessAlive(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0) return false
  try {
    process.kill(pid, 0)
    return true
  } catch (err) {
    return (err as NodeJS.ErrnoException).code === 'EPERM'
  }
}

function listTunnelStates(): TunnelState[] {
  const stateDir = join(process.env.XDG_CACHE_HOME || join(homedir(), '.cache'), 'idc', 'orca')
  const states: TunnelState[] = []
  try {
    for (const file of readdirSync(stateDir)) {
      if (!file.endsWith('.json')) continue
      try {
        const raw = readFileSync(join(stateDir, file), 'utf8')
        states.push(JSON.parse(raw) as TunnelState)
      } catch {
        // ignore malformed state file
      }
    }
  } catch {
    // state dir absent or unreadable
  }
  return states
}

function listActiveTunnels(): TunnelState[] {
  return listTunnelStates().filter(
    (state) => typeof state.pid === 'number' && isProcessAlive(state.pid)
  )
}

function findActiveTunnelForRepo(workspacePath: string): TunnelState | null {
  const repoRoot = resolve(resolveMainRepoRoot(workspacePath))
  const wsResolved = resolve(workspacePath)
  for (const state of listActiveTunnels()) {
    if (typeof state.repo_path !== 'string') continue
    const stateRepo = resolve(state.repo_path)
    if (stateRepo === repoRoot || stateRepo === wsResolved) {
      return state
    }
  }
  return null
}

function findTunnelForProjectRoot(projectRoot: string): TunnelState | null {
  for (const state of listActiveTunnels()) {
    if (
      typeof state.project_root === 'string' &&
      (state.project_root === projectRoot || projectRoot.startsWith(`${state.project_root}/`))
    ) {
      return state
    }
  }
  return null
}

function findHostRepoPathFromTunnelState(projectRoot: string): string | null {
  for (const state of listTunnelStates()) {
    if (state.project_root === projectRoot && typeof state.repo_path === 'string') {
      return state.repo_path
    }
  }
  return null
}

function extractRuntimeEnvId(workspaceId: string | undefined): string | null {
  if (!workspaceId) return null
  const match = workspaceId.match(/^identity:wt2:runtime(?:%3A|:)([^:]+):/i)
  return match ? decodeURIComponent(match[1]) : null
}

function extractRawWorktreePath(workspaceId: string | undefined): string | null {
  if (!workspaceId || workspaceId.startsWith('identity:') || workspaceId.startsWith('folder:')) {
    return null
  }
  const sep = workspaceId.indexOf('::')
  if (sep === -1) return null
  const rawPath = workspaceId.slice(sep + 2)
  return rawPath.length > 0 ? rawPath : null
}

let envNameCache: { fetchedAt: number; byId: Map<string, string> } | null = null

async function getEnvironmentNameById(
  envId: string,
  signal?: AbortSignal
): Promise<string | null> {
  const now = Date.now()
  if (envNameCache && now - envNameCache.fetchedAt < 10_000) {
    const cached = envNameCache.byId.get(envId)
    if (cached) return cached
  }
  const res = await runOrcaCli(['environment', 'list', '--json'], signal)
  if (res.exitCode !== 0) return null
  const parsed = parseJsonSafe<{
    ok?: boolean
    result?: { environments?: Array<{ id?: string; name?: string }> }
  }>(res.stdout)
  const byId = new Map<string, string>()
  for (const env of parsed?.result?.environments ?? []) {
    if (typeof env.id === 'string' && typeof env.name === 'string') {
      byId.set(env.id, env.name)
    }
  }
  envNameCache = { fetchedAt: now, byId }
  return byId.get(envId) ?? null
}

async function matchRemoteContextToTunnel(
  ctx: WorkspaceContext,
  tunnels: TunnelState[],
  signal?: AbortSignal
): Promise<{ tunnel: TunnelState | null; isRuntimeId: boolean }> {
  const rawPath = extractRawWorktreePath(ctx.workspaceId)
  if (rawPath) {
    const byPath = tunnels.find(
      (t) =>
        typeof t.project_root === 'string' &&
        (t.project_root === rawPath || rawPath.startsWith(`${t.project_root}/`))
    )
    if (byPath) return { tunnel: byPath, isRuntimeId: true }
  }

  const envId = extractRuntimeEnvId(ctx.workspaceId)
  if (envId) {
    const envName = await getEnvironmentNameById(envId, signal)
    if (envName) {
      const byEnv = tunnels.find((t) => t.env_name === envName)
      if (byEnv) return { tunnel: byEnv, isRuntimeId: true }
    }
    return { tunnel: null, isRuntimeId: true }
  }

  const displayName = ctx.displayName?.trim()
  const isFolderOrNonBranch =
    Boolean(ctx.workspaceId?.startsWith('folder:')) ||
    ctx.branch === '' ||
    displayName !== ctx.branch
  if (displayName && isFolderOrNonBranch) {
    const byName = tunnels.find(
      (t) =>
        t.env_name === displayName ||
        (typeof t.project_root === 'string' && basename(t.project_root) === displayName)
    )
    if (byName) return { tunnel: byName, isRuntimeId: false }
  }

  return { tunnel: null, isRuntimeId: false }
}

function findLocalWorkspaceForRemote(
  workspaces: WorkspaceRow[],
  remoteTunnel: TunnelState | null,
  focused: WorkspaceRow | null,
  ctx: WorkspaceContext | null
): WorkspaceRow | undefined {
  const localWorkspaces = workspaces.filter((w) => !isRemoteRuntimeHost(w.hostId))
  if (remoteTunnel?.repo_path) {
    const targetRepo = resolve(remoteTunnel.repo_path)
    const exact = localWorkspaces.find(
      (w) => resolve(w.path) === targetRepo || resolve(resolveMainRepoRoot(w.path)) === targetRepo
    )
    if (exact) return exact
  }
  const candidateNames = new Set<string>()
  if (remoteTunnel?.env_name) candidateNames.add(remoteTunnel.env_name)
  if (remoteTunnel?.project_root) candidateNames.add(basename(remoteTunnel.project_root))
  if (focused?.path) candidateNames.add(basename(focused.path))
  if (ctx?.displayName) candidateNames.add(ctx.displayName)
  for (const name of candidateNames) {
    const match = localWorkspaces.find(
      (w) => basename(resolveMainRepoRoot(w.path)) === name || w.project === name
    )
    if (match) return match
  }
  return undefined
}

function sleep(ms: number): Promise<void> {
  return new Promise((r) => setTimeout(r, ms))
}

function lastErrorLine(stderr: string): string {
  const lines = stderr
    .split('\n')
    .map((l) => l.trim())
    .filter(Boolean)
  return lines.at(-1) ?? 'Unknown error'
}

export default function activate(orca: OrcaWorkerApi): void {
  let busy = false
  hostVersionCache = null
  containerVersionCache.clear()

  async function resolveFocus(signal?: AbortSignal): Promise<FocusResolution> {
    const [rawCtx, list] = await Promise.all([
      orca.host.call('workspace.readContext'),
      orca.host.call('workspace.list')
    ])
    const ctx = (rawCtx as WorkspaceContext | null) ?? null
    const workspaces = list.workspaces as WorkspaceRow[]
    if (!ctx) {
      return { ctx: null, focused: null, workspaces, remoteTunnel: null, isRemote: false }
    }
    const focused = ctx.workspaceId
      ? (workspaces.find((w) => w.id === ctx.workspaceId) ?? null)
      : null
    if (focused) {
      if (isRemoteRuntimeHost(focused.hostId)) {
        return {
          ctx,
          focused,
          workspaces,
          remoteTunnel: findTunnelForProjectRoot(focused.path),
          isRemote: true
        }
      }
      return { ctx, focused, workspaces, remoteTunnel: null, isRemote: false }
    }

    const { tunnel, isRuntimeId } = await matchRemoteContextToTunnel(
      ctx,
      listActiveTunnels(),
      signal
    )
    return {
      ctx,
      focused: null,
      workspaces,
      remoteTunnel: tunnel,
      isRemote: Boolean(tunnel || isRuntimeId)
    }
  }

  async function setLocalProjectHidden(localWs: WorkspaceRow, hidden: boolean): Promise<void> {
    if (!orca.host.has('project.setHidden')) return
    let projectId = localWs.projectId ?? null
    if (!projectId && orca.host.has('project.list')) {
      try {
        const listed = (await orca.host.call('project.list')) as { projects?: ProjectRow[] }
        const targetRepo = resolve(resolveMainRepoRoot(localWs.path))
        const match = listed.projects?.find(
          (p) =>
            (p.hostId === 'local' || p.hostId === null) &&
            (resolve(p.path) === targetRepo || resolve(p.path) === resolve(localWs.path))
        )
        projectId = match?.id ?? null
      } catch {
        // ignore project.list errors
      }
    }
    if (!projectId) return
    try {
      await orca.host.call('project.setHidden', {
        projectId,
        hostId: 'local',
        hidden
      })
    } catch (err) {
      orca.log(`project.setHidden(${projectId}, ${String(hidden)}) failed: ${String(err)}`)
    }
  }

  function resolveHostRepoPath(res: FocusResolution): string | null {
    if (res.isRemote) {
      const localWs = findLocalWorkspaceForRemote(
        res.workspaces,
        res.remoteTunnel,
        res.focused,
        res.ctx
      )
      return (
        res.remoteTunnel?.repo_path ??
        (res.focused ? findHostRepoPathFromTunnelState(res.focused.path) : null) ??
        localWs?.path ??
        null
      )
    }
    return res.focused?.path ?? null
  }

  async function updateLauncherPill(hostRepoPath: string | null): Promise<void> {
    if (!hostRepoPath) {
      await orca.host.call('statusBar.update', { id: LAUNCHER_ITEM_ID, visible: false })
      return
    }
    const launcher = getLauncherPreference(hostRepoPath)
    const repoName = basename(resolveMainRepoRoot(hostRepoPath))
    const other = launcher === 'vscode' ? 'devcontainer up (CLI)' : 'VS Code (idc code)'
    await orca.host.call('statusBar.update', {
      id: LAUNCHER_ITEM_ID,
      text: launcherLabel(launcher),
      icon: launcher === 'vscode' ? 'code' : 'terminal',
      tone: launcher === 'vscode' ? 'accent' : 'neutral',
      tooltip: `Launcher for ${repoName}: ${launcherDescription(launcher)} — click to switch to ${other}`,
      visible: true
    })
  }

  async function updateVersionPill(
    envName: string | null,
    fallbackVersion?: string | null,
    force = false
  ): Promise<void> {
    if (!envName) {
      await orca.host.call('statusBar.update', { id: VERSION_ITEM_ID, visible: false })
      return
    }
    const [hostVer, containerVer] = await Promise.all([
      getHostOrcaVersion({ force }),
      getContainerOrcaVersion(envName, { force, fallback: fallbackVersion })
    ])
    if (!containerVer) {
      await orca.host.call('statusBar.update', { id: VERSION_ITEM_ID, visible: false })
      return
    }
    if (hostVer && containerVer !== hostVer) {
      await orca.host.call('statusBar.update', {
        id: VERSION_ITEM_ID,
        text: `v${containerVer} → ${hostVer}`,
        icon: 'download',
        tone: 'warning',
        tooltip: `In-container Orca server (${envName}) is v${containerVer}, host is v${hostVer} — click to update`,
        visible: true
      })
      return
    }
    await orca.host.call('statusBar.update', {
      id: VERSION_ITEM_ID,
      text: `v${containerVer}`,
      icon: 'check',
      tone: 'neutral',
      tooltip: `In-container Orca server (${envName}) v${containerVer} is up to date — click to check or reinstall`,
      visible: true
    })
  }

  async function refreshStatusBar(): Promise<void> {
    if (busy) return
    try {
      const resolution = await resolveFocus()
      const { ctx, focused, workspaces, remoteTunnel, isRemote } = resolution
      if (isRemote) {
        const envLabel =
          remoteTunnel?.env_name ||
          (focused ? basename(focused.path) : null) ||
          ctx?.displayName ||
          'container'
        const hostRepoPath = resolveHostRepoPath(resolution)
        await orca.host.call('statusBar.update', {
          id: STATUS_ITEM_ID,
          text: 'In Devcontainer',
          icon: 'package',
          tone: 'success',
          tooltip: `Running inside devcontainer (${envLabel}) — click to switch back to host workspace`,
          visible: true
        })
        await updateLauncherPill(hostRepoPath)
        await updateVersionPill(
          remoteTunnel?.env_name ?? envLabel,
          remoteTunnel?.server_version ?? null
        )
        return
      }

      if (!focused) {
        await orca.host.call('statusBar.update', { id: STATUS_ITEM_ID, visible: false })
        await orca.host.call('statusBar.update', { id: LAUNCHER_ITEM_ID, visible: false })
        await orca.host.call('statusBar.update', { id: VERSION_ITEM_ID, visible: false })
        return
      }

      if (!hasDevcontainerConfig(focused.path)) {
        await orca.host.call('statusBar.update', { id: STATUS_ITEM_ID, visible: false })
        await orca.host.call('statusBar.update', { id: LAUNCHER_ITEM_ID, visible: false })
        await orca.host.call('statusBar.update', { id: VERSION_ITEM_ID, visible: false })
        return
      }

      const launcher = getLauncherPreference(focused.path)
      await updateLauncherPill(focused.path)

      const activeTunnel = findActiveTunnelForRepo(focused.path)
      const remote = findMatchingRemoteWorkspace(workspaces, focused)
      if (remote) {
        await orca.host.call('statusBar.update', {
          id: STATUS_ITEM_ID,
          text: 'Devcontainer (Ready)',
          icon: 'package',
          tone: 'accent',
          tooltip: 'Switch to devcontainer workspace',
          visible: true
        })
        await updateVersionPill(
          activeTunnel?.env_name ?? basename(resolveMainRepoRoot(focused.path)),
          activeTunnel?.server_version ?? null
        )
        return
      }

      if (activeTunnel) {
        const portLabel = activeTunnel.host_port ? ` on 127.0.0.1:${activeTunnel.host_port}` : ''
        await orca.host.call('statusBar.update', {
          id: STATUS_ITEM_ID,
          text: 'Devcontainer (Running)',
          icon: 'package',
          tone: 'success',
          tooltip: `Switch to running devcontainer workspace${portLabel} (hides local duplicate from sidebar)`,
          visible: true
        })
        await updateVersionPill(
          activeTunnel.env_name ?? basename(resolveMainRepoRoot(focused.path)),
          activeTunnel.server_version ?? null
        )
        return
      }

      await orca.host.call('statusBar.update', {
        id: STATUS_ITEM_ID,
        text: 'Devcontainer',
        icon: 'package',
        tone: 'neutral',
        tooltip: `Start via ${launcherDescription(launcher)} and switch to devcontainer workspace`,
        visible: true
      })
      await updateVersionPill(null)
    } catch (err) {
      orca.log(`refreshStatusBar failed: ${String(err)}`)
    }
  }

  orca.events.on('workspace.changed', () => {
    void refreshStatusBar()
  })

  orca.commands.register('idc.openInDevcontainer', async (_args, context) => {
    if (busy) {
      return 'Devcontainer operation already in progress.'
    }

    const { ctx, focused, workspaces, remoteTunnel, isRemote } = await resolveFocus(context.signal)
    if (isRemote) {
      const localWs = findLocalWorkspaceForRemote(workspaces, remoteTunnel, focused, ctx)
      if (localWs) {
        await setLocalProjectHidden(localWs, false)
        await orca.host.call('workspace.open', { workspaceId: localWs.id })
        return `Switched to host workspace ${localWs.name}.`
      }
      await orca.host.call('notifications.show', {
        title: 'Devcontainer',
        body: 'This workspace is running inside a devcontainer.'
      })
      return 'Already inside a devcontainer workspace.'
    }

    if (!focused) {
      await orca.host.call('notifications.show', {
        title: 'Devcontainer',
        body: 'Focus a workspace first to open it in a devcontainer.'
      })
      return 'No focused workspace.'
    }

    const existingRemote = findMatchingRemoteWorkspace(workspaces, focused)
    if (existingRemote) {
      await orca.host.call('workspace.open', { workspaceId: existingRemote.id })
      await setLocalProjectHidden(focused, true)
      return `Opened devcontainer workspace ${existingRemote.name}.`
    }

    if (!hasDevcontainerConfig(focused.path)) {
      await orca.host.call('notifications.show', {
        title: 'No devcontainer found',
        body: 'No devcontainer.json found for this workspace. Run `idc init` first.'
      })
      return 'No devcontainer.json found.'
    }

    busy = true
    try {
      const existingTunnel = findActiveTunnelForRepo(focused.path)
      if (existingTunnel?.env_name && existingTunnel.project_root) {
        const revealed = await revealPairedDevcontainerWorkspace(
          existingTunnel.env_name,
          existingTunnel.project_root,
          (msg) => orca.log(msg),
          context.signal
        )
        if (revealed) {
          await setLocalProjectHidden(focused, true)
          return `Switched to devcontainer workspace ${existingTunnel.env_name}.`
        }
      }

      const launcher = getLauncherPreference(focused.path)
      await orca.host.call('statusBar.update', {
        id: STATUS_ITEM_ID,
        text: launcher === 'vscode' ? 'Starting via VS Code...' : 'Starting Devcontainer...',
        icon: 'package',
        tone: 'warning',
        tooltip: `Starting devcontainer via ${launcherDescription(launcher)}`,
        visible: true
      })

      orca.log(`Running idc orca --launcher ${launcher} for ${focused.path}`)
      const result = await runIdc(['orca', '--launcher', launcher, focused.path], context.signal)
      if (result.exitCode !== 0) {
        const msg = lastErrorLine(result.stderr)
        orca.log(`idc orca failed (${result.exitCode}): ${result.stderr}`)
        await orca.host.call('notifications.show', {
          title: 'Failed to open devcontainer',
          body: msg
        })
        return `Failed: ${msg}`
      }

      // Check briefly whether a runtime: workspace appeared (e.g. from a recipe-backed checkout).
      let target: WorkspaceRow | undefined
      for (let attempt = 0; attempt < 5 && !target; attempt++) {
        const refreshed = await orca.host.call('workspace.list')
        target = findMatchingRemoteWorkspace(refreshed.workspaces as WorkspaceRow[], focused)
        if (!target && attempt < 4) {
          await sleep(300)
        }
      }

      if (target) {
        await orca.host.call('workspace.open', { workspaceId: target.id })
        await setLocalProjectHidden(focused, true)
        return `Opened devcontainer workspace ${target.name}.`
      }

      const tunnel = findActiveTunnelForRepo(focused.path)
      const repoName = tunnel?.env_name || basename(resolveMainRepoRoot(focused.path))
      if (tunnel?.env_name && tunnel.project_root) {
        const revealed = await revealPairedDevcontainerWorkspace(
          tunnel.env_name,
          tunnel.project_root,
          (msg) => orca.log(msg),
          context.signal
        )
        if (revealed) {
          await setLocalProjectHidden(focused, true)
          return `Switched to devcontainer workspace ${repoName}.`
        }
      }

      const portSuffix = tunnel?.host_port ? ` on 127.0.0.1:${tunnel.host_port}` : ''
      await orca.host.call('notifications.show', {
        title: 'Devcontainer ready',
        body: `Paired '${repoName}'${portSuffix}. Open '${repoName}' from the remote hosts sidebar to run shells and chats inside the container.`
      })
      return `Devcontainer paired for ${repoName}.`
    } finally {
      busy = false
      await refreshStatusBar()
    }
  })

  orca.commands.register('idc.toggleLauncher', async (_args, context) => {
    const resolution = await resolveFocus(context.signal)
    const hostRepoPath = resolveHostRepoPath(resolution)
    if (!hostRepoPath) {
      await orca.host.call('notifications.show', {
        title: 'Devcontainer launcher',
        body: 'Focus a devcontainer workspace first to change its launcher preference.'
      })
      return 'No devcontainer workspace focused.'
    }

    if (!resolution.isRemote && !hasDevcontainerConfig(hostRepoPath)) {
      await orca.host.call('notifications.show', {
        title: 'No devcontainer found',
        body: 'No devcontainer.json found for this workspace.'
      })
      return 'No devcontainer.json found.'
    }

    const current = getLauncherPreference(hostRepoPath)
    const next: OrcaLauncher = current === 'vscode' ? 'cli' : 'vscode'
    setLauncherPreference(hostRepoPath, next)

    const repoName = basename(resolveMainRepoRoot(hostRepoPath))
    await updateLauncherPill(hostRepoPath)

    // When switching CLI -> VS Code on a running container, attach VS Code immediately
    // without rebuilding so the user gets VS Code bridges right away.
    const isRunning = resolution.isRemote || findActiveTunnelForRepo(hostRepoPath) !== null
    if (next === 'vscode' && isRunning) {
      orca.log(`Attaching VS Code to running devcontainer ${hostRepoPath} via idc code`)
      const attach = await runIdc(['code', hostRepoPath], context.signal)
      if (attach.exitCode !== 0) {
        const msg = lastErrorLine(attach.stderr)
        await orca.host.call('notifications.show', {
          title: 'Devcontainer launcher: VS Code',
          body: `Saved VS Code for ${repoName}, but opening VS Code failed: ${msg}`
        })
        void refreshStatusBar()
        return `Launcher for ${repoName} set to vscode (attach failed: ${msg}).`
      }
      await orca.host.call('notifications.show', {
        title: 'Devcontainer launcher: VS Code',
        body: `Saved VS Code for ${repoName} and attached to the running container.`
      })
      void refreshStatusBar()
      return `Launcher for ${repoName} set to vscode and attached VS Code.`
    }

    await orca.host.call('notifications.show', {
      title: `Devcontainer launcher: ${launcherLabel(next)}`,
      body: `Saved ${launcherDescription(next)} as the launcher for ${repoName}.`
    })
    void refreshStatusBar()
    return `Launcher for ${repoName} set to ${next}.`
  })

  orca.commands.register('idc.upgradeServer', async (_args, context) => {
    if (busy) {
      return 'Devcontainer operation already in progress.'
    }

    const resolution = await resolveFocus(context.signal)
    const hostRepoPath = resolveHostRepoPath(resolution)
    if (!hostRepoPath) {
      await orca.host.call('notifications.show', {
        title: 'Orca server update',
        body: 'Could not determine host repository path for this devcontainer.'
      })
      return 'Host repository path not found.'
    }

    if (!resolution.isRemote && !hasDevcontainerConfig(hostRepoPath)) {
      await orca.host.call('notifications.show', {
        title: 'No devcontainer found',
        body: 'No devcontainer.json found for this workspace.'
      })
      return 'No devcontainer.json found.'
    }

    const tunnelBefore = resolution.remoteTunnel ?? findActiveTunnelForRepo(hostRepoPath)
    const envName = tunnelBefore?.env_name || basename(resolveMainRepoRoot(hostRepoPath))

    const [hostVer, containerVer] = await Promise.all([
      getHostOrcaVersion({ force: true, signal: context.signal }),
      getContainerOrcaVersion(envName, {
        force: true,
        fallback: tunnelBefore?.server_version ?? null,
        signal: context.signal
      })
    ])

    if (hostVer && containerVer && hostVer === containerVer) {
      await updateVersionPill(envName, containerVer, false)
      await orca.host.call('notifications.show', {
        title: 'Orca server up to date',
        body: `'${envName}' is already running Orca server v${containerVer} (matches host).`
      })
      return `Orca server for ${envName} is already up to date (v${containerVer}).`
    }

    busy = true
    try {
      const targetLabel = hostVer ? `v${hostVer}` : 'latest'
      await orca.host.call('statusBar.update', {
        id: VERSION_ITEM_ID,
        text: `Updating ${targetLabel}...`,
        icon: 'refresh',
        tone: 'warning',
        tooltip: `Upgrading in-container Orca server (${envName}) to ${targetLabel}`,
        visible: true
      })

      orca.log(`Upgrading in-container Orca server for ${hostRepoPath} via idc orca --upgrade`)
      const result = await runIdc(['orca', '--upgrade', hostRepoPath], context.signal)
      if (result.exitCode !== 0) {
        const msg = lastErrorLine(result.stderr)
        orca.log(`idc orca --upgrade failed (${result.exitCode}): ${result.stderr}`)
        await orca.host.call('notifications.show', {
          title: 'Failed to update Orca server',
          body: msg
        })
        return `Failed: ${msg}`
      }

      containerVersionCache.delete(envName)
      hostVersionCache = null

      const tunnelAfter = findActiveTunnelForRepo(hostRepoPath)
      const newVer =
        (await getContainerOrcaVersion(envName, {
          force: true,
          fallback: tunnelAfter?.server_version ?? hostVer,
          signal: context.signal
        })) ?? hostVer

      if (resolution.isRemote && tunnelAfter?.env_name && tunnelAfter.project_root) {
        await revealPairedDevcontainerWorkspace(
          tunnelAfter.env_name,
          tunnelAfter.project_root,
          (msg) => orca.log(msg),
          context.signal
        )
      }

      const verText = newVer ? `v${newVer}` : targetLabel
      await orca.host.call('notifications.show', {
        title: 'Orca server updated',
        body: `Updated '${envName}' Orca server to ${verText}.`
      })
      return `Updated Orca server for ${envName} to ${verText}.`
    } finally {
      busy = false
      await refreshStatusBar()
    }
  })

  orca.commands.register('idc.rebuildDevcontainer', async (_args, context) => {
    if (busy) {
      return 'Devcontainer operation already in progress.'
    }

    const resolution = await resolveFocus(context.signal)
    const hostRepoPath = resolveHostRepoPath(resolution)
    if (!hostRepoPath) {
      await orca.host.call('notifications.show', {
        title: 'Devcontainer',
        body: 'Could not determine host repository path for this workspace.'
      })
      return 'Host repository path not found.'
    }

    if (!resolution.isRemote && !hasDevcontainerConfig(hostRepoPath)) {
      await orca.host.call('notifications.show', {
        title: 'No devcontainer found',
        body: 'No devcontainer.json found for this workspace.'
      })
      return 'No devcontainer.json found.'
    }

    const localWs = resolution.isRemote
      ? findLocalWorkspaceForRemote(
          resolution.workspaces,
          resolution.remoteTunnel,
          resolution.focused,
          resolution.ctx
        )
      : (resolution.focused ?? undefined)

    busy = true
    try {
      const launcher = getLauncherPreference(hostRepoPath)
      const repoName = basename(resolveMainRepoRoot(hostRepoPath))
      await orca.host.call('statusBar.update', {
        id: STATUS_ITEM_ID,
        text: 'Rebuilding Devcontainer...',
        icon: 'package',
        tone: 'warning',
        tooltip: `Rebuilding ${repoName} via ${launcherDescription(launcher)}`,
        visible: true
      })

      orca.log(`Rebuilding devcontainer ${hostRepoPath} via idc orca --rebuild --launcher ${launcher}`)
      const result = await runIdc(
        ['orca', '--rebuild', '--launcher', launcher, hostRepoPath],
        context.signal
      )
      if (result.exitCode !== 0) {
        const msg = lastErrorLine(result.stderr)
        orca.log(`idc orca --rebuild failed (${result.exitCode}): ${result.stderr}`)
        await orca.host.call('notifications.show', {
          title: 'Failed to rebuild devcontainer',
          body: msg
        })
        return `Failed: ${msg}`
      }

      const tunnel = findActiveTunnelForRepo(hostRepoPath)
      const envName = tunnel?.env_name || repoName
      if (tunnel?.env_name && tunnel.project_root) {
        const revealed = await revealPairedDevcontainerWorkspace(
          tunnel.env_name,
          tunnel.project_root,
          (msg) => orca.log(msg),
          context.signal
        )
        if (revealed && localWs) {
          await setLocalProjectHidden(localWs, true)
        }
      }

      await orca.host.call('notifications.show', {
        title: 'Devcontainer rebuilt',
        body: `Respawned '${envName}' and reconnected Orca + pir fleet.`
      })
      return `Rebuilt devcontainer ${envName}.`
    } finally {
      busy = false
      await refreshStatusBar()
    }
  })

  orca.commands.register('idc.openInVSCode', async (_args, context) => {
    const resolution = await resolveFocus(context.signal)
    const hostRepoPath = resolveHostRepoPath(resolution)
    if (!hostRepoPath) {
      await orca.host.call('notifications.show', {
        title: 'Devcontainer',
        body: 'Could not determine host repository path for this workspace.'
      })
      return 'Host repository path not found.'
    }

    orca.log(`Opening ${hostRepoPath} in VS Code via idc code`)
    const result = await runIdc(['code', hostRepoPath], context.signal)
    if (result.exitCode !== 0) {
      const msg = lastErrorLine(result.stderr)
      await orca.host.call('notifications.show', {
        title: 'Failed to open VS Code',
        body: msg
      })
      return `Failed: ${msg}`
    }
    return `Opened ${basename(resolveMainRepoRoot(hostRepoPath))} in VS Code.`
  })

  orca.commands.register('idc.stopDevcontainer', async (_args, context) => {
    const { ctx, focused, workspaces, remoteTunnel, isRemote } = await resolveFocus(context.signal)
    if (!focused && !isRemote) {
      return 'No focused workspace.'
    }

    const localWs = isRemote
      ? findLocalWorkspaceForRemote(workspaces, remoteTunnel, focused, ctx)
      : (focused ?? undefined)

    let hostRepoPath: string | null = null
    if (isRemote) {
      hostRepoPath =
        remoteTunnel?.repo_path ??
        (focused ? findHostRepoPathFromTunnelState(focused.path) : null) ??
        localWs?.path ??
        null
    } else if (focused) {
      hostRepoPath = focused.path
    }

    if (!hostRepoPath) {
      await orca.host.call('notifications.show', {
        title: 'Devcontainer',
        body: 'Could not determine host repository path for this devcontainer.'
      })
      return 'Host repository path not found.'
    }

    if (localWs) {
      await setLocalProjectHidden(localWs, false)
      if (isRemote) {
        await orca.host.call('workspace.open', { workspaceId: localWs.id })
      }
    }

    const result = await runIdc(['orca', '--stop', hostRepoPath], context.signal)
    if (result.exitCode !== 0) {
      const msg = lastErrorLine(result.stderr)
      await orca.host.call('notifications.show', {
        title: 'Failed to stop devcontainer server',
        body: msg
      })
      return `Failed: ${msg}`
    }

    await orca.host.call('notifications.show', {
      title: 'Devcontainer disconnected',
      body: `Stopped Orca tunnel and server for ${basename(resolveMainRepoRoot(hostRepoPath))}.`
    })
    void refreshStatusBar()
    return 'Stopped devcontainer server.'
  })

  void refreshStatusBar()
}
