import { chmodSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { assert, describe, mockHost, mountWorker, test } from 'orca/testing'
import * as workerModule from './main.ts'

function withTempDir(fn: (dir: string) => Promise<void>): () => Promise<void> {
  return async () => {
    const dir = mkdtempSync(join(tmpdir(), 'idc-orca-plugin-test-'))
    const origXdg = process.env.XDG_CACHE_HOME
    const origCfg = process.env.XDG_CONFIG_HOME
    const origBin = process.env.IDC_BIN
    const origOrcaBin = process.env.ORCA_BIN
    process.env.XDG_CACHE_HOME = join(dir, 'cache')
    process.env.XDG_CONFIG_HOME = join(dir, 'config')
    try {
      await fn(dir)
    } finally {
      if (origXdg === undefined) delete process.env.XDG_CACHE_HOME
      else process.env.XDG_CACHE_HOME = origXdg
      if (origCfg === undefined) delete process.env.XDG_CONFIG_HOME
      else process.env.XDG_CONFIG_HOME = origCfg
      if (origBin === undefined) delete process.env.IDC_BIN
      else process.env.IDC_BIN = origBin
      if (origOrcaBin === undefined) delete process.env.ORCA_BIN
      else process.env.ORCA_BIN = origOrcaBin
      rmSync(dir, { recursive: true, force: true })
    }
  }
}

function statusUpdatesFor(
  host: ReturnType<typeof mockHost>,
  id: string
): Array<{ id?: string; text?: string; icon?: string; tone?: string; visible?: boolean }> {
  return (
    host.callsOf('statusBar.update') as Array<{
      id?: string
      text?: string
      icon?: string
      tone?: string
      visible?: boolean
    }>
  ).filter((u) => u.id === id)
}

function flushAsync(ms = 30): Promise<void> {
  return new Promise((r) => setTimeout(r, ms))
}

async function waitForCondition(check: () => boolean, timeoutMs = 2000): Promise<void> {
  const deadline = Date.now() + timeoutMs
  while (!check() && Date.now() < deadline) {
    await flushAsync(20)
  }
}

describe('idc-devcontainer worker', () => {
  test(
    'hides status bar item when focused workspace has no devcontainer.json',
    withTempDir(async (dir) => {
      const repo = join(dir, 'plain-repo')
      mkdirSync(repo, { recursive: true })
      const host = mockHost({
        results: {
          'workspace.readContext': {
            workspaceId: 'ws-local',
            branch: 'main',
            displayName: 'main',
            terminals: []
          },
          'workspace.list': {
            workspaces: [
              {
                id: 'ws-local',
                kind: 'worktree',
                name: 'main',
                project: 'plain-repo',
                path: repo,
                branch: 'main',
                hostId: 'local'
              }
            ],
            truncated: false
          }
        }
      })

      const worker = await mountWorker(workerModule, { host })
      await flushAsync()

      assert.equal(worker.refusals.length, 0)
      const updates = host.callsOf('statusBar.update') as { visible?: boolean }[]
      assert.ok(updates.length >= 1)
      assert.equal(updates.at(-1)?.visible, false)
    })
  )

  test(
    'shows Devcontainer status bar item for devcontainer repo and detects running tunnel state',
    withTempDir(async (dir) => {
      const repo = join(dir, 'my-app')
      mkdirSync(join(repo, '.devcontainer'), { recursive: true })
      writeFileSync(join(repo, '.devcontainer', 'devcontainer.json'), '{}')

      const host = mockHost({
        results: {
          'workspace.readContext': {
            workspaceId: 'ws-local',
            branch: 'main',
            displayName: 'main',
            terminals: []
          },
          'workspace.list': {
            workspaces: [
              {
                id: 'ws-local',
                kind: 'worktree',
                name: 'main',
                project: 'my-app',
                path: repo,
                branch: 'main',
                hostId: 'local'
              }
            ],
            truncated: false
          }
        }
      })

      const worker = await mountWorker(workerModule, { host })
      await flushAsync()

      let updates = statusUpdatesFor(host, 'devcontainer')
      assert.equal(updates.at(-1)?.visible, true)
      assert.equal(updates.at(-1)?.text, 'Devcontainer')
      assert.equal(updates.at(-1)?.tone, 'neutral')

      // Simulate an active detached idc orca tunnel using the current test PID.
      const stateDir = join(process.env.XDG_CACHE_HOME!, 'idc', 'orca')
      mkdirSync(stateDir, { recursive: true })
      writeFileSync(
        join(stateDir, 'abc123def456.json'),
        JSON.stringify({
          pid: process.pid,
          host_port: 41234,
          container_port: 38078,
          project_root: '/workspaces/my-app',
          repo_path: repo,
          env_name: 'my-app'
        })
      )

      await worker.emit('workspace.changed', {
        context: { workspaceId: 'ws-local', branch: 'main', displayName: 'main', terminals: [] }
      })
      await waitForCondition(
        () => statusUpdatesFor(host, 'devcontainer').at(-1)?.text === 'Devcontainer (Running)'
      )

      updates = statusUpdatesFor(host, 'devcontainer')
      assert.equal(updates.at(-1)?.text, 'Devcontainer (Running)')
      assert.equal(updates.at(-1)?.tone, 'success')
      assert.equal(worker.refusals.length, 0)
    })
  )

  test(
    'switches directly to matching runtime: workspace when one already exists',
    withTempDir(async (dir) => {
      const repo = join(dir, 'my-app')
      mkdirSync(join(repo, '.devcontainer'), { recursive: true })
      writeFileSync(join(repo, '.devcontainer', 'devcontainer.json'), '{}')

      const host = mockHost({
        results: {
          'workspace.readContext': {
            workspaceId: 'ws-local',
            branch: 'main',
            displayName: 'main',
            terminals: []
          },
          'workspace.list': {
            workspaces: [
              {
                id: 'ws-local',
                kind: 'worktree',
                name: 'main',
                project: 'my-app',
                path: repo,
                branch: 'main',
                hostId: 'local'
              },
              {
                id: 'ws-remote',
                kind: 'worktree',
                name: 'dev',
                project: 'my-app',
                path: '/workspaces/my-app',
                branch: 'main',
                hostId: 'runtime:env-123'
              }
            ],
            truncated: false
          },
          'workspace.open': { opened: true }
        }
      })

      const worker = await mountWorker(workerModule, { host })
      await flushAsync()

      const result = await worker.command('idc.openInDevcontainer')
      assert.match(String(result), /Opened devcontainer workspace dev/)
      const openCalls = host.callsOf('workspace.open') as { workspaceId: string }[]
      assert.deepEqual(openCalls, [{ workspaceId: 'ws-remote' }])
      assert.equal(worker.refusals.length, 0)
    })
  )

  test(
    'runs idc orca and idc orca --stop via IDC_BIN for local workspace commands',
    withTempDir(async (dir) => {
      const repo = join(dir, 'my-app')
      mkdirSync(join(repo, '.devcontainer'), { recursive: true })
      writeFileSync(join(repo, '.devcontainer', 'devcontainer.json'), '{}')

      const argsLog = join(dir, 'idc-args.log')
      const fakeIdc = join(dir, 'fake-idc.sh')
      writeFileSync(fakeIdc, `#!/bin/sh\necho "$@" >> "${argsLog}"\nexit 0\n`)
      chmodSync(fakeIdc, 0o755)
      process.env.IDC_BIN = fakeIdc

      const host = mockHost({
        results: {
          'workspace.readContext': {
            workspaceId: 'ws-local',
            branch: 'main',
            displayName: 'main',
            terminals: []
          },
          'workspace.list': {
            workspaces: [
              {
                id: 'ws-local',
                kind: 'worktree',
                name: 'main',
                project: 'my-app',
                path: repo,
                branch: 'main',
                hostId: 'local'
              }
            ],
            truncated: false
          }
        }
      })

      const worker = await mountWorker(workerModule, { host })
      await flushAsync()

      const openRes = await worker.command('idc.openInDevcontainer')
      assert.match(String(openRes), /Devcontainer paired for my-app/)

      const stopRes = await worker.command('idc.stopDevcontainer')
      assert.match(String(stopRes), /Stopped devcontainer server/)

      const recorded = readFileSync(argsLog, 'utf8').trim().split('\n')
      assert.deepEqual(recorded, [`orca --launcher cli ${repo}`, `orca --stop ${repo}`])
      assert.equal(worker.refusals.length, 0)
    })
  )

  test(
    'detects devcontainer.json on the main repo for a git worktree workspace',
    withTempDir(async (dir) => {
      const mainRepo = join(dir, 'main-repo')
      const wtDir = join(dir, 'wt-feature')
      mkdirSync(join(mainRepo, '.devcontainer'), { recursive: true })
      mkdirSync(join(mainRepo, '.git', 'worktrees', 'wt-feature'), { recursive: true })
      mkdirSync(wtDir, { recursive: true })
      writeFileSync(join(mainRepo, '.devcontainer', 'devcontainer.json'), '{}')
      writeFileSync(join(wtDir, '.git'), `gitdir: ${join(mainRepo, '.git', 'worktrees', 'wt-feature')}\n`)

      const host = mockHost({
        results: {
          'workspace.readContext': {
            workspaceId: 'ws-wt',
            branch: 'feature',
            displayName: 'wt-feature',
            terminals: []
          },
          'workspace.list': {
            workspaces: [
              {
                id: 'ws-wt',
                kind: 'worktree',
                name: 'wt-feature',
                project: 'main-repo',
                path: wtDir,
                branch: 'feature',
                hostId: 'local'
              }
            ],
            truncated: false
          }
        }
      })

      const worker = await mountWorker(workerModule, { host })
      await flushAsync()

      const updates = statusUpdatesFor(host, 'devcontainer')
      assert.equal(updates.at(-1)?.visible, true)
      assert.equal(updates.at(-1)?.text, 'Devcontainer')
      assert.equal(worker.refusals.length, 0)
    })
  )

  test(
    'reveals paired devcontainer workspace directly when tunnel is already running',
    withTempDir(async (dir) => {
      const repo = join(dir, '3D_Printing')
      mkdirSync(join(repo, '.devcontainer'), { recursive: true })
      writeFileSync(join(repo, '.devcontainer', 'devcontainer.json'), '{}')

      const stateDir = join(process.env.XDG_CACHE_HOME!, 'idc', 'orca')
      mkdirSync(stateDir, { recursive: true })
      writeFileSync(
        join(stateDir, 'running.json'),
        JSON.stringify({
          pid: process.pid,
          host_port: 38183,
          container_port: 38078,
          project_root: '/workspaces/3D_Printing',
          repo_path: repo,
          env_name: '3D_Printing'
        })
      )

      const orcaLog = join(dir, 'orca-args.log')
      const fakeOrca = join(dir, 'fake-orca.sh')
      writeFileSync(
        fakeOrca,
        [
          '#!/bin/sh',
          `echo "$@" >> "${orcaLog}"`,
          'case "$*" in',
          '  *"repo list"*) echo \'{"ok":true,"result":{"repos":[{"id":"r1","path":"/workspaces/3D_Printing","kind":"git"}]}}\' ;;',
          '  *"terminal list"*) echo \'{"ok":true,"result":{"terminals":[{"handle":"term_existing"}]}}\' ;;',
          '  *"terminal focus"*) echo \'{"ok":true,"result":{"focus":{"handle":"term_existing","navigated":true}}}\' ;;',
          '  *) echo \'{"ok":false}\'; exit 1 ;;',
          'esac',
          ''
        ].join('\n')
      )
      chmodSync(fakeOrca, 0o755)
      process.env.ORCA_BIN = fakeOrca

      const idcLog = join(dir, 'idc-args.log')
      const fakeIdc = join(dir, 'fake-idc.sh')
      writeFileSync(fakeIdc, `#!/bin/sh\necho "$@" >> "${idcLog}"\nexit 0\n`)
      chmodSync(fakeIdc, 0o755)
      process.env.IDC_BIN = fakeIdc

      const host = mockHost({
        results: {
          'workspace.readContext': {
            workspaceId: 'ws-local',
            branch: 'main',
            displayName: 'main',
            terminals: []
          },
          'workspace.list': {
            workspaces: [
              {
                id: 'ws-local',
                kind: 'worktree',
                name: 'main',
                project: '3D_Printing',
                path: repo,
                branch: 'main',
                hostId: 'local'
              }
            ],
            truncated: false
          }
        }
      })

      const worker = await mountWorker(workerModule, { host })
      await flushAsync()

      const res = await worker.command('idc.openInDevcontainer')
      assert.match(String(res), /Switched to devcontainer workspace 3D_Printing/)
      const orcaCalls = readFileSync(orcaLog, 'utf8').trim().split('\n')
      assert.ok(orcaCalls.some((l) => l.includes('terminal focus --terminal term_existing')))
      assert.equal(worker.refusals.length, 0)
    })
  )

  test(
    'starts idc orca then creates and focuses a terminal in the paired devcontainer workspace',
    withTempDir(async (dir) => {
      const repo = join(dir, 'fresh-app')
      mkdirSync(join(repo, '.devcontainer'), { recursive: true })
      writeFileSync(join(repo, '.devcontainer', 'devcontainer.json'), '{}')

      const stateDir = join(process.env.XDG_CACHE_HOME!, 'idc', 'orca')
      const stateFile = join(stateDir, 'fresh.json')
      const fakeIdc = join(dir, 'fake-idc.sh')
      writeFileSync(
        fakeIdc,
        [
          '#!/bin/sh',
          `mkdir -p "${stateDir}"`,
          `cat > "${stateFile}" <<EOF`,
          `{"pid":${process.pid},"host_port":40001,"container_port":38078,"project_root":"/workspaces/fresh-app","repo_path":"${repo}","env_name":"fresh-app"}`,
          'EOF',
          'exit 0',
          ''
        ].join('\n')
      )
      chmodSync(fakeIdc, 0o755)
      process.env.IDC_BIN = fakeIdc

      const orcaLog = join(dir, 'orca-args.log')
      const fakeOrca = join(dir, 'fake-orca.sh')
      writeFileSync(
        fakeOrca,
        [
          '#!/bin/sh',
          `echo "$@" >> "${orcaLog}"`,
          'case "$*" in',
          '  *"repo list"*) echo \'{"ok":true,"result":{"repos":[{"id":"r2","path":"/workspaces/fresh-app","kind":"folder"}]}}\' ;;',
          '  *"terminal list"*) echo \'{"ok":true,"result":{"terminals":[]}}\' ;;',
          '  *"terminal create"*) echo \'{"ok":true,"result":{"terminal":{"handle":"term_new"}}}\' ;;',
          '  *"terminal focus"*) echo \'{"ok":true,"result":{"focus":{"handle":"term_new","navigated":true}}}\' ;;',
          '  *) echo \'{"ok":false}\'; exit 1 ;;',
          'esac',
          ''
        ].join('\n')
      )
      chmodSync(fakeOrca, 0o755)
      process.env.ORCA_BIN = fakeOrca

      const host = mockHost({
        results: {
          'workspace.readContext': {
            workspaceId: 'ws-local',
            branch: 'main',
            displayName: 'main',
            terminals: []
          },
          'workspace.list': {
            workspaces: [
              {
                id: 'ws-local',
                kind: 'folder',
                name: 'fresh-app',
                project: 'fresh-app',
                path: repo,
                branch: null,
                hostId: 'local'
              }
            ],
            truncated: false
          }
        }
      })

      const worker = await mountWorker(workerModule, { host })
      await flushAsync()

      const res = await worker.command('idc.openInDevcontainer')
      assert.match(String(res), /Switched to devcontainer workspace fresh-app/)
      const orcaCalls = readFileSync(orcaLog, 'utf8').trim().split('\n')
      assert.ok(orcaCalls.some((l) => l.includes('terminal create --worktree path:/workspaces/fresh-app')))
      assert.ok(orcaCalls.some((l) => l.includes('terminal focus --terminal term_new')))
      assert.equal(worker.refusals.length, 0)
    })
  )

  test(
    'shows In Devcontainer pill in remote container workspace, hides local duplicate on enter, and unhides on switch back',
    withTempDir(async (dir) => {
      const repo = join(dir, '3D_Printing')
      mkdirSync(join(repo, '.devcontainer'), { recursive: true })
      writeFileSync(join(repo, '.devcontainer', 'devcontainer.json'), '{}')

      const stateDir = join(process.env.XDG_CACHE_HOME!, 'idc', 'orca')
      mkdirSync(stateDir, { recursive: true })
      writeFileSync(
        join(stateDir, 'running.json'),
        JSON.stringify({
          pid: process.pid,
          host_port: 38183,
          container_port: 38183,
          project_root: '/workspaces/3D_Printing',
          repo_path: repo,
          env_name: '3D_Printing'
        })
      )

      const fakeOrca = join(dir, 'fake-orca.sh')
      writeFileSync(
        fakeOrca,
        [
          '#!/bin/sh',
          'case "$*" in',
          '  *"environment list"*) echo \'{"ok":true,"result":{"environments":[{"id":"env-3d","name":"3D_Printing"}]}}\' ;;',
          '  *"repo list"*) echo \'{"ok":true,"result":{"repos":[{"id":"r1","path":"/workspaces/3D_Printing","kind":"git"}]}}\' ;;',
          '  *"terminal list"*) echo \'{"ok":true,"result":{"terminals":[{"handle":"term_existing"}]}}\' ;;',
          '  *"terminal focus"*) echo \'{"ok":true,"result":{"focus":{"handle":"term_existing","navigated":true}}}\' ;;',
          '  *) echo \'{"ok":false}\'; exit 1 ;;',
          'esac',
          ''
        ].join('\n')
      )
      chmodSync(fakeOrca, 0o755)
      process.env.ORCA_BIN = fakeOrca

      // 1. Focused on local workspace -> entering devcontainer hides local duplicate
      const localHost = mockHost({
        results: {
          'workspace.readContext': {
            workspaceId: 'ws-local',
            branch: 'main',
            displayName: 'main',
            terminals: []
          },
          'workspace.list': {
            workspaces: [
              {
                id: 'ws-local',
                kind: 'worktree',
                name: 'main',
                project: '3D_Printing',
                projectId: 'proj-local-3d',
                path: repo,
                branch: 'main',
                hostId: 'local'
              }
            ],
            truncated: false
          }
        }
      })

      const localWorker = await mountWorker(workerModule, { host: localHost })
      await flushAsync()
      await localWorker.command('idc.openInDevcontainer')

      const hideCalls = localHost.callsOf('project.setHidden') as Array<{
        projectId: string
        hostId?: string
        hidden: boolean
      }>
      assert.deepEqual(hideCalls, [{ projectId: 'proj-local-3d', hostId: 'local', hidden: true }])
      assert.equal(localWorker.refusals.length, 0)

      // 2. Focused on remote paired workspace (absent from workspace.list) -> pill shows & click returns to host
      const remoteHost = mockHost({
        results: {
          'workspace.readContext': {
            workspaceId: 'identity:wt2:runtime%3Aenv-3d:inst-1',
            branch: 'main',
            displayName: 'main',
            terminals: []
          },
          'workspace.list': {
            workspaces: [
              {
                id: 'ws-local',
                kind: 'worktree',
                name: 'main',
                project: '3D_Printing',
                projectId: 'proj-local-3d',
                path: repo,
                branch: 'main',
                hostId: 'local'
              }
            ],
            truncated: false
          },
          'workspace.open': { opened: true }
        }
      })

      const remoteWorker = await mountWorker(workerModule, { host: remoteHost })
      await flushAsync()

      const updates = statusUpdatesFor(remoteHost, 'devcontainer')
      assert.equal(updates.at(-1)?.visible, true)
      assert.equal(updates.at(-1)?.text, 'In Devcontainer')
      assert.equal(updates.at(-1)?.tone, 'success')
      const launcherUpdates = statusUpdatesFor(remoteHost, 'devcontainer-launcher')
      assert.equal(launcherUpdates.at(-1)?.visible, true)
      assert.equal(launcherUpdates.at(-1)?.text, 'CLI')

      const backRes = await remoteWorker.command('idc.openInDevcontainer')
      assert.match(String(backRes), /Switched to host workspace main/)
      const unhideCalls = remoteHost.callsOf('project.setHidden') as Array<{
        projectId: string
        hostId?: string
        hidden: boolean
      }>
      assert.deepEqual(unhideCalls, [{ projectId: 'proj-local-3d', hostId: 'local', hidden: false }])
      const openCalls = remoteHost.callsOf('workspace.open') as Array<{ workspaceId: string }>
      assert.deepEqual(openCalls, [{ workspaceId: 'ws-local' }])
      assert.equal(remoteWorker.refusals.length, 0)
    })
  )

  test(
    'stops devcontainer from remote container workspace and unhides local workspace',
    withTempDir(async (dir) => {
      const repo = join(dir, 'mazda_6e_integrations')
      mkdirSync(join(repo, '.devcontainer'), { recursive: true })
      writeFileSync(join(repo, '.devcontainer', 'devcontainer.json'), '{}')

      const stateDir = join(process.env.XDG_CACHE_HOME!, 'idc', 'orca')
      mkdirSync(stateDir, { recursive: true })
      writeFileSync(
        join(stateDir, 'mazda.json'),
        JSON.stringify({
          pid: process.pid,
          host_port: 38793,
          container_port: 38793,
          project_root: '/workspaces/mazda_6e_integrations',
          repo_path: repo,
          env_name: 'mazda_6e_integrations'
        })
      )

      const idcLog = join(dir, 'idc-stop.log')
      const fakeIdc = join(dir, 'fake-idc.sh')
      writeFileSync(fakeIdc, `#!/bin/sh\necho "$@" >> "${idcLog}"\nexit 0\n`)
      chmodSync(fakeIdc, 0o755)
      process.env.IDC_BIN = fakeIdc

      const host = mockHost({
        results: {
          'workspace.readContext': {
            workspaceId: 'folder:remote-folder-1',
            branch: '',
            displayName: 'mazda_6e_integrations',
            terminals: []
          },
          'workspace.list': {
            workspaces: [
              {
                id: 'folder:local-folder-1',
                kind: 'folder',
                name: 'mazda_6e_integrations',
                project: 'mazda_6e_integrations',
                projectId: 'proj-local-mazda',
                path: repo,
                branch: null,
                hostId: 'local'
              }
            ],
            truncated: false
          },
          'workspace.open': { opened: true }
        }
      })

      const worker = await mountWorker(workerModule, { host })
      await flushAsync()

      const updates = statusUpdatesFor(host, 'devcontainer')
      assert.equal(updates.at(-1)?.visible, true)
      assert.equal(updates.at(-1)?.text, 'In Devcontainer')

      const stopRes = await worker.command('idc.stopDevcontainer')
      assert.match(String(stopRes), /Stopped devcontainer server/)
      assert.deepEqual(host.callsOf('project.setHidden'), [
        { projectId: 'proj-local-mazda', hostId: 'local', hidden: false }
      ])
      assert.deepEqual(host.callsOf('workspace.open'), [{ workspaceId: 'folder:local-folder-1' }])
      assert.equal(readFileSync(idcLog, 'utf8').trim(), `orca --stop ${repo}`)
      assert.equal(worker.refusals.length, 0)
    })
  )

  test(
    'toggles per-environment launcher preference between CLI and VS Code and passes --launcher vscode',
    withTempDir(async (dir) => {
      const repo = join(dir, '3D_Printing')
      mkdirSync(join(repo, '.devcontainer'), { recursive: true })
      writeFileSync(join(repo, '.devcontainer', 'devcontainer.json'), '{}')

      const argsLog = join(dir, 'idc-args.log')
      const fakeIdc = join(dir, 'fake-idc.sh')
      writeFileSync(fakeIdc, `#!/bin/sh\necho "$@" >> "${argsLog}"\nexit 0\n`)
      chmodSync(fakeIdc, 0o755)
      process.env.IDC_BIN = fakeIdc

      const host = mockHost({
        results: {
          'workspace.readContext': {
            workspaceId: 'ws-local',
            branch: 'main',
            displayName: 'main',
            terminals: []
          },
          'workspace.list': {
            workspaces: [
              {
                id: 'ws-local',
                kind: 'worktree',
                name: 'main',
                project: '3D_Printing',
                path: repo,
                branch: 'main',
                hostId: 'local'
              }
            ],
            truncated: false
          }
        }
      })

      const worker = await mountWorker(workerModule, { host })
      await flushAsync()

      assert.equal(statusUpdatesFor(host, 'devcontainer-launcher').at(-1)?.text, 'CLI')

      const toggleRes = await worker.command('idc.toggleLauncher')
      assert.match(String(toggleRes), /set to vscode/)
      assert.equal(statusUpdatesFor(host, 'devcontainer-launcher').at(-1)?.text, 'VS Code')

      await worker.command('idc.openInDevcontainer')
      await worker.command('idc.openInVSCode')

      const recorded = readFileSync(argsLog, 'utf8').trim().split('\n')
      assert.deepEqual(recorded, [`orca --launcher vscode ${repo}`, `code ${repo}`])
      assert.equal(worker.refusals.length, 0)
    })
  )

  test(
    'attaches VS Code immediately when toggling CLI to VS Code on a running container and supports rebuild',
    withTempDir(async (dir) => {
      const repo = join(dir, '3D_Printing')
      mkdirSync(join(repo, '.devcontainer'), { recursive: true })
      writeFileSync(join(repo, '.devcontainer', 'devcontainer.json'), '{}')

      const stateDir = join(process.env.XDG_CACHE_HOME!, 'idc', 'orca')
      mkdirSync(stateDir, { recursive: true })
      writeFileSync(
        join(stateDir, 'running.json'),
        JSON.stringify({
          pid: process.pid,
          host_port: 38183,
          container_port: 38183,
          project_root: '/workspaces/3D_Printing',
          repo_path: repo,
          env_name: '3D_Printing'
        })
      )

      const argsLog = join(dir, 'idc-args.log')
      const fakeIdc = join(dir, 'fake-idc.sh')
      writeFileSync(fakeIdc, `#!/bin/sh\necho "$@" >> "${argsLog}"\nexit 0\n`)
      chmodSync(fakeIdc, 0o755)
      process.env.IDC_BIN = fakeIdc

      const fakeOrca = join(dir, 'fake-orca.sh')
      writeFileSync(
        fakeOrca,
        [
          '#!/bin/sh',
          'case "$*" in',
          '  *"repo list"*) echo \'{"ok":true,"result":{"repos":[{"id":"r1","path":"/workspaces/3D_Printing","kind":"git"}]}}\' ;;',
          '  *"terminal list"*) echo \'{"ok":true,"result":{"terminals":[{"handle":"term_1"}]}}\' ;;',
          '  *"terminal focus"*) echo \'{"ok":true,"result":{"focus":{"handle":"term_1","navigated":true}}}\' ;;',
          '  *) echo \'{"ok":false}\'; exit 1 ;;',
          'esac',
          ''
        ].join('\n')
      )
      chmodSync(fakeOrca, 0o755)
      process.env.ORCA_BIN = fakeOrca

      const host = mockHost({
        results: {
          'workspace.readContext': {
            workspaceId: 'ws-local',
            branch: 'main',
            displayName: 'main',
            terminals: []
          },
          'workspace.list': {
            workspaces: [
              {
                id: 'ws-local',
                kind: 'worktree',
                name: 'main',
                project: '3D_Printing',
                projectId: 'proj-3d',
                path: repo,
                branch: 'main',
                hostId: 'local'
              }
            ],
            truncated: false
          }
        }
      })

      const worker = await mountWorker(workerModule, { host })
      await flushAsync()

      // Toggle CLI -> VS Code on running container attaches VS Code immediately
      const toggleRes = await worker.command('idc.toggleLauncher')
      assert.match(String(toggleRes), /attached VS Code/)

      // Rebuild runs idc orca --rebuild --launcher vscode <repo> and reveals workspace
      const rebuildRes = await worker.command('idc.rebuildDevcontainer')
      assert.match(String(rebuildRes), /Rebuilt devcontainer 3D_Printing/)

      const recorded = readFileSync(argsLog, 'utf8').trim().split('\n')
      assert.deepEqual(recorded, [`code ${repo}`, `orca --rebuild --launcher vscode ${repo}`])
      assert.equal(worker.refusals.length, 0)
    })
  )

  test(
    'shows outdated Orca server version pill and upgrades via idc orca --upgrade on click',
    withTempDir(async (dir) => {
      const repo = join(dir, '3D_Printing')
      mkdirSync(join(repo, '.devcontainer'), { recursive: true })
      writeFileSync(join(repo, '.devcontainer', 'devcontainer.json'), '{}')

      const stateDir = join(process.env.XDG_CACHE_HOME!, 'idc', 'orca')
      mkdirSync(stateDir, { recursive: true })
      const stateFile = join(stateDir, 'running.json')
      writeFileSync(
        stateFile,
        JSON.stringify({
          pid: process.pid,
          host_port: 38183,
          container_port: 38183,
          project_root: '/workspaces/3D_Printing',
          repo_path: repo,
          env_name: '3D_Printing',
          server_version: '1.4.327'
        })
      )

      const verMarker = join(dir, 'container-ver.txt')
      writeFileSync(verMarker, '1.4.327', 'utf8')

      const argsLog = join(dir, 'idc-args.log')
      const fakeIdc = join(dir, 'fake-idc.sh')
      writeFileSync(
        fakeIdc,
        [
          '#!/bin/sh',
          `echo "$@" >> "${argsLog}"`,
          `printf '1.4.329' > "${verMarker}"`,
          'exit 0',
          ''
        ].join('\n')
      )
      chmodSync(fakeIdc, 0o755)
      process.env.IDC_BIN = fakeIdc

      const fakeOrca = join(dir, 'fake-orca.sh')
      writeFileSync(
        fakeOrca,
        [
          '#!/bin/sh',
          'case "$*" in',
          '  "--version") echo "1.4.329" ;;',
          `  *"status --json"*) v=$(cat "${verMarker}"); echo "{\\"ok\\":true,\\"result\\":{\\"runtime\\":{\\"appVersion\\":\\"$v\\"}}}" ;;`,
          '  *"environment list"*) echo \'{"ok":true,"result":{"environments":[{"id":"env-3d","name":"3D_Printing"}]}}\' ;;',
          '  *"repo list"*) echo \'{"ok":true,"result":{"repos":[{"id":"r1","path":"/workspaces/3D_Printing","kind":"git"}]}}\' ;;',
          '  *"terminal list"*) echo \'{"ok":true,"result":{"terminals":[{"handle":"term_1"}]}}\' ;;',
          '  *"terminal focus"*) echo \'{"ok":true,"result":{"focus":{"handle":"term_1","navigated":true}}}\' ;;',
          '  *) echo \'{"ok":false}\'; exit 1 ;;',
          'esac',
          ''
        ].join('\n')
      )
      chmodSync(fakeOrca, 0o755)
      process.env.ORCA_BIN = fakeOrca

      const host = mockHost({
        results: {
          'workspace.readContext': {
            workspaceId: 'identity:wt2:runtime%3Aenv-3d:inst-1',
            branch: 'main',
            displayName: 'main',
            terminals: []
          },
          'workspace.list': {
            workspaces: [
              {
                id: 'ws-local',
                kind: 'worktree',
                name: 'main',
                project: '3D_Printing',
                path: repo,
                branch: 'main',
                hostId: 'local'
              }
            ],
            truncated: false
          }
        }
      })

      const worker = await mountWorker(workerModule, { host })
      await waitForCondition(() => statusUpdatesFor(host, 'devcontainer-version').length > 0)

      // Initial state: warning pill showing container -> host version drift
      let verUpdates = statusUpdatesFor(host, 'devcontainer-version')
      assert.equal(verUpdates.at(-1)?.visible, true)
      assert.equal(verUpdates.at(-1)?.text, 'v1.4.327 → 1.4.329')
      assert.equal(verUpdates.at(-1)?.tone, 'warning')
      assert.equal(verUpdates.at(-1)?.icon, 'download')

      // Click version pill -> runs `idc orca --upgrade <repo>` and updates pill to current
      const upgradeRes = await worker.command('idc.upgradeServer')
      assert.match(String(upgradeRes), /Updated Orca server for 3D_Printing to v1\.4\.329/)
      assert.equal(readFileSync(argsLog, 'utf8').trim(), `orca --upgrade ${repo}`)

      await waitForCondition(
        () => statusUpdatesFor(host, 'devcontainer-version').at(-1)?.text === 'v1.4.329'
      )
      verUpdates = statusUpdatesFor(host, 'devcontainer-version')
      assert.equal(verUpdates.at(-1)?.text, 'v1.4.329')
      assert.equal(verUpdates.at(-1)?.tone, 'neutral')
      assert.equal(verUpdates.at(-1)?.icon, 'check')

      // Clicking again while up to date is a no-op notification
      const secondRes = await worker.command('idc.upgradeServer')
      assert.match(String(secondRes), /already up to date/)
      assert.equal(readFileSync(argsLog, 'utf8').trim().split('\n').length, 1)
      assert.equal(worker.refusals.length, 0)
    })
  )
})
