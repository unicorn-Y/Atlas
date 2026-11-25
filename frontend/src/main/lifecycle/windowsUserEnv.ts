import { execFile } from 'node:child_process'

export function parseRegQueryValue(stdout: string, name: string): string | null {
  if (!stdout || !name) return null
  const pattern = /^(\S+)\s+(?:REG_SZ|REG_EXPAND_SZ)\s+(.*)$/i
  for (const raw of stdout.split(/\r?\n/)) {
    const match = raw.trim().match(pattern)
    if (match?.[1].toLowerCase() === name.toLowerCase()) return match[2]
  }
  return null
}

export function expandWindowsEnvRefs(value: string, env: NodeJS.ProcessEnv = process.env): string {
  return value.replace(/%([^%]+)%/g, (whole, variable: string) => {
    const key = Object.keys(env).find(candidate => candidate.toUpperCase() === variable.toUpperCase())
    return key && env[key] !== undefined ? env[key]! : whole
  })
}

export async function readWindowsUserEnvVar(name: string, options: {
  platform?: NodeJS.Platform; env?: NodeJS.ProcessEnv;
  exec?: (file: string, args: string[], options: { encoding: 'utf8'; windowsHide: boolean; timeout: number }) => Promise<string>
} = {}): Promise<string | null> {
  const { platform = process.platform, env = process.env, exec = ((file, args, execOptions) => new Promise<string>((resolve, reject) => {
    execFile(file, args, execOptions, (error, stdout) => error ? reject(error) : resolve(stdout))
  })) } = options
  if (platform !== 'win32' || !name) return null
  try {
    const output = await exec('reg', ['query', 'HKCU\\Environment', '/v', name], { encoding: 'utf8', windowsHide: true, timeout: 2500 })
    const raw = parseRegQueryValue(String(output), name)
    return raw === null ? null : expandWindowsEnvRefs(raw, env).trim() || null
  } catch { return null }
}
