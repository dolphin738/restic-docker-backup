/**
 * repoUrl 纯函数护栏（审查🟡：自 repo/index.vue 抽出的 URL 组译/解析逻辑）。
 *
 * 锁定语义：
 * - **compose ↔ parse 严格互逆**：组译出的 URL 必须解析回同一组字段（无假脏的关键——
 *   formDirty 用「组译 URL ≠ savedUrl」判定，不互逆就会出现没改也脏/改了不脏）；
 * - **s3 三种方言**（裸 endpoint / `s3://` / 带协议头）都能解析，且 `s3://` 归一成裸 host；
 * - **非法输入一律 null**（调用方落 raw 原文回退）：旧方言残串、缺 bucket、未知 scheme；
 * - **isS3Endpoint 拒绝 `cn-north-1:mybucket:` 形残串**（restic 0.19.1 + minio-go 域名校验口径）。
 */

import { describe, expect, it } from 'vitest'

import {
  composeRepoUrl,
  findRcloneRemoteUsers,
  isS3Endpoint,
  parseRepoUrl,
  parseS3Url,
  resolveRcloneTarget,
  suggestBuckets,
  suggestEndpoints,
  type RepoFormFields,
  type RepoTypeKey,
  type RepoUrlFields,
} from '@/utils/repoUrl'

function fields(over: Partial<RepoUrlFields>): RepoUrlFields {
  return {
    type: '',
    path: '',
    endpoint: '',
    bucket: '',
    user: '',
    server: '',
    url: '',
    remote: '',
    raw: '',
    ...over,
  }
}

// E1：RepoFormFields 必须是 RepoUrlFields 的超集（编译期），字段集不漂移。
type _ExtendsCheck = RepoFormFields extends RepoUrlFields ? true : never
const _extendsOk: _ExtendsCheck = true
void _extendsOk

describe('仓库字段形状单一来源（E1）', () => {
  it('RepoFormFields = 地址字段 + name/id/hostTag，两 reactive 共用此形状', () => {
    const form: RepoFormFields = {
      ...fields({}),
      name: 'r', id: 'rid', hostTag: 'host',
    }
    // 结构化兼容：composeRepoUrl 只吃地址字段，多余元数据不影响
    expect(composeRepoUrl(form)).toBe('')  // type 空 → 回落 raw 原文（此处为空串）
    expect(Object.keys(form).sort()).toEqual([
      'bucket', 'endpoint', 'hostTag', 'id', 'name', 'path', 'raw', 'remote', 'server', 'type', 'url', 'user',
    ])
  })
})

describe('composeRepoUrl', () => {
  it('八种类型按 restic 方言组译', () => {
    expect(composeRepoUrl(fields({ type: 'local', path: '/srv/repo' }))).toBe('/srv/repo')
    expect(composeRepoUrl(fields({ type: 's3', endpoint: 's3.eu-central-1.amazonaws.com', bucket: 'bkt', path: 'prefix' })))
      .toBe('s3:s3.eu-central-1.amazonaws.com/bkt/prefix')
    expect(composeRepoUrl(fields({ type: 's3', endpoint: 's3.eu-central-1.amazonaws.com', bucket: 'bkt' })))
      .toBe('s3:s3.eu-central-1.amazonaws.com/bkt')
    expect(composeRepoUrl(fields({ type: 'b2', bucket: 'my-bucket', path: '/repo' }))).toBe('b2:my-bucket:/repo')
    expect(composeRepoUrl(fields({ type: 'gcs', bucket: 'my-bucket', path: '/repo' }))).toBe('gs:my-bucket:/repo')
    expect(composeRepoUrl(fields({ type: 'azure', bucket: 'container', path: '/repo' }))).toBe('azure:container:/repo')
    expect(composeRepoUrl(fields({ type: 'sftp', user: 'u1', server: 'h1', path: '/srv' }))).toBe('sftp:u1@h1:/srv')
    expect(composeRepoUrl(fields({ type: 'rest', url: 'https://h:8000/' }))).toBe('https://h:8000/')
    expect(composeRepoUrl(fields({ type: 'rclone', remote: 'gdrive', path: 'backup' }))).toBe('rclone:gdrive:backup')
  })

  it('path 的前导斜杠被规整（b2/gcs/azure/sftp/rclone 单冒号方言不容双斜杠）', () => {
    expect(composeRepoUrl(fields({ type: 'b2', bucket: 'b', path: '//repo' }))).toBe('b2:b:/repo')
    expect(composeRepoUrl(fields({ type: 'rclone', remote: 'r', path: '/x' }))).toBe('rclone:r:x')
  })

  it('type 为空回落 raw 原文', () => {
    expect(composeRepoUrl(fields({ raw: 'whatever:legacy' }))).toBe('whatever:legacy')
  })
})

describe('parseRepoUrl（与 compose 互逆）', () => {
  const cases: Array<[RepoUrlFields, string]> = [
    [fields({ type: 'local', path: '/srv/repo' }), '/srv/repo'],
    [fields({ type: 's3', endpoint: 's3.eu-central-1.amazonaws.com', bucket: 'bkt', path: 'prefix/sub' }), ''],
    [fields({ type: 'b2', bucket: 'my-bucket', path: 'repo' }), ''],
    [fields({ type: 'gcs', bucket: 'my-bucket', path: 'a/b' }), ''],
    [fields({ type: 'azure', bucket: 'container', path: 'repo' }), ''],
    [fields({ type: 'sftp', user: 'u1', server: 'h1', path: 'srv' }), ''],
    [fields({ type: 'rest', url: 'https://h:8000/' }), ''],
    [fields({ type: 'rclone', remote: 'gdrive', path: 'backup/x' }), ''],
  ]
  for (const [f] of cases) {
    const composed = composeRepoUrl(f)
    it(`compose → parse 互逆：${composed}`, () => {
      const parsed = parseRepoUrl(f.type as RepoTypeKey, composed)
      expect(parsed).not.toBeNull()
      for (const [k, v] of Object.entries(parsed ?? {})) {
        expect(f[k as keyof RepoUrlFields]).toBe(v)
      }
      // 再组译一次仍是同一 URL（无假脏闭环）
      expect(composeRepoUrl({ ...f, ...parsed } as RepoUrlFields)).toBe(composed)
    })
  }

  it('s3:// 形态解析并归一成裸 host', () => {
    expect(parseRepoUrl('s3', 's3://s3.amazonaws.com/bkt/prefix')).toEqual({
      endpoint: 's3.amazonaws.com',
      bucket: 'bkt',
      path: 'prefix',
    })
  })

  it('s3 带协议头形态：endpoint 保留 scheme（UseHTTP 语义）', () => {
    expect(parseS3Url('s3:http://127.0.0.1:9000/bkt')).toEqual({
      endpoint: 'http://127.0.0.1:9000',
      bucket: 'bkt',
      path: '',
    })
    expect(parseS3Url('s3:https://minio.example.com/bkt/a/b')).toEqual({
      endpoint: 'https://minio.example.com',
      bucket: 'bkt',
      path: 'a/b',
    })
  })

  it('非法输入一律 null（raw 回退）', () => {
    expect(parseRepoUrl('s3', 's3:cn-north-1:mybucket:')).toBeNull() // 旧方言残串
    expect(parseRepoUrl('s3', 's3:host/')).toBeNull() // 缺 bucket
    expect(parseRepoUrl('b2', 'no-colon-here')).toBeNull()
    expect(parseRepoUrl('sftp', 'no-at-sign')).toBeNull()
    expect(parseRepoUrl('rclone', 'no-colon')).toBeNull()
  })

  /**
   * A2 后端 deep module（app/utils/rclone_url.py）的共享边界向量。
   *
   * 后端口径：大小写不敏感、缺 path 段（rclone:foo）不识别、空 remote（rclone::p）不识别。
   * 前端 parseRepoUrl 当前：大小写敏感、缺冒号才 null、idx=0 空 remote 不拒——口径不同。
   * 本组用同一批输入把两侧实际结果固化，作为跨语言对齐的显式对照表；
   * 若日后决定让前端追平后端，改的是前端实现，届时本组断言随之更新（不是反向把后端改回宽松）。
   */
  it('A2 共享边界向量：后端 rclone_url 口径对照（跨语言，当前有意的差异留痕）', () => {
    // 后端 remote_of: rclone:foo -> None；前端 parseRepoUrl: null（本例一致）
    expect(parseRepoUrl('rclone', 'rclone:foo')).toBeNull()
    // 后端 rclone::p -> None（空 remote 拒）；前端当前允许空 remote -> {remote:'', path:'p'}
    expect(parseRepoUrl('rclone', 'rclone::p')).toEqual({ remote: '', path: 'p' })
    // 后端 RCLONE:foo:bar -> 'foo'（大小写不敏感）；前端当前不识别前缀 -> remote='RCLONE'
    expect(parseRepoUrl('rclone', 'RCLONE:foo:bar')).toEqual({ remote: 'RCLONE', path: 'foo:bar' })
    // 后端 rclone:foo: -> remote='foo'、path=''；前端一致（空 path 允许）
    expect(parseRepoUrl('rclone', 'rclone:foo:')).toEqual({ remote: 'foo', path: '' })
  })

  it('sftp 方言不含端口：server 带冒号时端口段落入 path（dialect 限制，非回归）', () => {
    // restic sftp 后端 URL 为 user@host:path，host 无端口位——带端口的 server 无法
    // 经 URL roundtrip（如需端口走 --option sftp.args 注入），此处固化该已知限制
    expect(parseRepoUrl('sftp', 'sftp:u1@h1:2222:/srv')).toEqual({
      user: 'u1',
      server: 'h1',
      path: '2222:/srv',
    })
  })

  it('local 的 local: 前缀按裸路径回显', () => {
    expect(parseRepoUrl('local', 'local:/srv/repo')).toEqual({ path: '/srv/repo' })
    expect(parseRepoUrl('local', '/srv/repo')).toEqual({ path: '/srv/repo' })
  })
})

describe('isS3Endpoint', () => {
  it('接受裸 host / host:port / IPv6 / 带协议头', () => {
    expect(isS3Endpoint('s3.amazonaws.com')).toBe(true)
    expect(isS3Endpoint('127.0.0.1:9000')).toBe(true)
    expect(isS3Endpoint('[::1]:9000')).toBe(true)
    expect(isS3Endpoint('https://minio.example.com')).toBe(true)
  })

  it('拒绝旧方言残串与带路径的串', () => {
    expect(isS3Endpoint('cn-north-1:mybucket:')).toBe(false)
    expect(isS3Endpoint('host/path')).toBe(false)
  })
})

describe('resolveRcloneTarget（rclone 实际落盘路径）', () => {
  const cryptLocal = { type: 'crypt', params: { remote: '/home/222' } }
  const cryptRemote = { type: 'crypt', params: { remote: 'onedrive:backup' } }

  it('crypt 段 + 本地底层：底层绝对路径 + 段内子目录', () => {
    expect(resolveRcloneTarget('mycrypt', 'restic', cryptLocal)).toEqual({
      kind: 'crypt',
      target: '/home/222/restic',
    })
  })

  it('crypt 段 + 网盘底层：保留底层冒号方言', () => {
    expect(resolveRcloneTarget('mycrypt', 'restic', cryptRemote)).toEqual({
      kind: 'crypt',
      target: 'onedrive:backup/restic',
    })
  })

  it('crypt 段 + 路径为空：落点就是底层目标本身', () => {
    expect(resolveRcloneTarget('mycrypt', '', cryptLocal)).toEqual({
      kind: 'crypt',
      target: '/home/222',
    })
  })

  it('非 crypt 段：只能按 remote:path 示意（段内路径不暴露）', () => {
    expect(resolveRcloneTarget('gdrive', 'backup/restic', { type: 'drive' })).toEqual({
      kind: 'remote',
      target: 'gdrive:backup/restic',
    })
  })

  it('未探测到该段 → unknown（仅回显输入）', () => {
    expect(resolveRcloneTarget('ghost', 'restic', null)).toEqual({
      kind: 'unknown',
      target: 'ghost:restic',
    })
  })

  it('前导斜杠剥除；远端名为空 → null', () => {
    expect(resolveRcloneTarget('mycrypt', '/restic', cryptLocal)).toEqual({
      kind: 'crypt',
      target: '/home/222/restic',
    })
    expect(resolveRcloneTarget('  ', 'restic', cryptLocal)).toBeNull()
  })

  it('底层路径带尾斜杠时不产生双斜杠', () => {
    expect(
      resolveRcloneTarget('mycrypt', 'restic', { type: 'crypt', params: { remote: '/home/222/' } }),
    ).toEqual({ kind: 'crypt', target: '/home/222/restic' })
  })
})

describe('仓库派生建议（E2：两页共享的 rclone/s3 派生算法）', () => {
  const repo = (id: string, name: string, type: string, url: string | null) => ({ id, name, type, url })

  it('suggestBuckets：s3/b2/gcs/azure 按各自方言取桶，去重，跳过空 url', () => {
    const repos = [
      repo('r1', 'a', 's3', 's3:s3.amazonaws.com/bkt-a/prefix'),
      repo('r2', 'b', 'b2', 'b2:bkt-b:/srv'),
      repo('r3', 'c', 'gcs', 'gs:bkt-c:/srv'),
      repo('r4', 'd', 'azure', 'azure:cont-d:/srv'),
      repo('r5', 'e', 's3', 's3:other.com/bkt-a/p'),
      repo('r6', 'f', 's3', 's3:host/'),
      repo('r7', 'g', 'local', ''),
      repo('r8', 'h', 'rclone', 'rclone:remote:path'),
    ]
    expect(suggestBuckets(repos)).toEqual(['bkt-a', 'bkt-b', 'bkt-c', 'cont-d'])
  })

  it('suggestBuckets：rclone 无 bucket 概念，不取桶', () => {
    expect(suggestBuckets([repo('r1', 'a', 'rclone', 'rclone:remote:bkt')])).toEqual([])
  })

  it('suggestEndpoints：base 初值保留在前 + s3 仓库 endpoint 追加去重', () => {
    const repos = [
      repo('r1', 'a', 's3', 's3:s3.amazonaws.com/bkt/p'),
      repo('r2', 'b', 's3', 's3:minio.local/bkt2/p'),
      repo('r3', 'c', 's3', 's3:s3.amazonaws.com/bkt3/p'),
      repo('r4', 'd', 'b2', 'b2:bkt:/srv'),
      repo('r5', 'e', 's3', ''),
    ]
    expect(suggestEndpoints(repos, ['https://default.example.com'])).toEqual([
      'https://default.example.com',
      's3.amazonaws.com',
      'minio.local',
    ])
  })

  it('suggestEndpoints：base 缺省为空（NewRepoStep 口径）', () => {
    expect(suggestEndpoints([repo('r1', 'a', 's3', 's3:host/bkt/p')])).toEqual(['host'])
  })

  it('findRcloneRemoteUsers：同远端/同路径判定，排除自身，前导斜杠归一', () => {
    const repos = [
      repo('self', '本仓', 'rclone', 'rclone:drive:/restic'),
      repo('r2', '同路径', 'rclone', 'rclone:drive:restic'),
      repo('r3', '异路径', 'rclone', 'rclone:drive:other'),
      repo('r4', '异远端', 'rclone', 'rclone:other:restic'),
      repo('r5', '坏 url', 'rclone', 'rclone:nocolon'),
      repo('r6', '非 rclone', 's3', 's3:host/bkt/p'),
    ]
    expect(findRcloneRemoteUsers(repos, 'drive', '/restic', 'self')).toEqual([
      { id: 'r2', name: '同路径', path: 'restic', samePath: true },
      { id: 'r3', name: '异路径', path: 'other', samePath: false },
    ])
    expect(findRcloneRemoteUsers(repos, 'drive', 'restic', 'self')[0].samePath).toBe(true)
  })

  it('findRcloneRemoteUsers：远端名为空 → 空；excludeId 缺省不过滤', () => {
    const repos = [repo('r1', 'a', 'rclone', 'rclone:drive:restic')]
    expect(findRcloneRemoteUsers(repos, '', 'restic')).toEqual([])
    expect(findRcloneRemoteUsers(repos, 'drive', 'x')).toHaveLength(1)
  })
})

