import { cpus, totalmem, machine as osMachine } from 'node:os';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';

const execFileAsync = promisify(execFile);

/**
 * Sources for the DSH-aligned machine description. Getters are injected so a refused
 * source can be simulated without touching the real machine, and every field stays
 * optional except platform/app_arch (which are constants for a running process).
 */
export interface DeviceInfoSources {
  platform: () => string;
  os: () => string | undefined;
  appArch: () => string;
  cpu: () => string | undefined;
  memoryGib: () => string;
  processArch?: () => string | undefined;
  nativeArch?: () => string | undefined;
  gpu?: () => string | undefined;
}

export const defaultDeviceInfoSources: DeviceInfoSources = {
  platform: () => process.platform,
  os: () => process.getSystemVersion(),
  appArch: () => process.arch,
  cpu: () => cpus()[0]?.model,
  memoryGib: () => (totalmem() / 1024 ** 3).toFixed(1),
  processArch: () => process.arch,
  nativeArch: detectNativeArch,
};

/**
 * Build `platform=...; os=...; app_arch=...; cpu=...; memory_gib=...`.
 * A field whose source throws, returns undefined or returns '' is omitted; nothing is
 * fabricated. Hostname, username, serial numbers and other identifying data are never
 * collected, matching DSH device-info semantics.
 */
export function readDeviceInfo(sources: DeviceInfoSources = defaultDeviceInfoSources): string {
  const fields = [`platform=${sources.platform()}`];
  collect(fields, 'os', () => sources.os());
  fields.push(`app_arch=${sources.appArch()}`);
  collect(fields, 'process_arch', () => sources.processArch?.());
  collect(fields, 'native_arch', () => sources.nativeArch?.());
  collect(fields, 'cpu', () => sources.cpu());
  collect(fields, 'memory_gib', () => sources.memoryGib());
  collect(fields, 'gpu', () => sources.gpu?.());
  return fields.join('; ');
}

/** Async counterpart for the main-process IPC path; GPU info never blocks the event loop. */
export async function readHostDeviceInfo(
  sources: DeviceInfoSources = defaultDeviceInfoSources,
  gpuProbe: () => Promise<string | undefined> = probeElectronGpu,
): Promise<string> {
  const [gpu, nativeArch] = await Promise.all([
    Promise.resolve().then(() => sources.gpu ? sources.gpu() : gpuProbe()).catch(() => undefined),
    Promise.resolve().then(() => sources.nativeArch ? sources.nativeArch() : probeNativeArch()).catch(() => undefined),
  ]);
  return readDeviceInfo({ ...sources, nativeArch: () => nativeArch, gpu: () => gpu });
}

function detectNativeArch(): string | undefined {
  if (process.platform === 'win32') {
    // WOW64 publishes the native architecture explicitly; machine() is the native
    // host machine from the OS, unlike arch() which reports the Node executable.
    const wow64 = process.env.PROCESSOR_ARCHITEW6432;
    if (wow64) return recognizedArch(wow64);
    const machine = normalizeArch(osMachine());
    return machine === 'unknown' ? undefined : machine;
  }
  if (process.platform === 'darwin') {
    // Synchronous callers omit this field; async host probe below checks Rosetta.
    if (process.arch === 'x64') return undefined;
  }
  return normalizedMachine();
}

async function probeNativeArch(): Promise<string | undefined> {
  if (process.platform !== 'darwin' || process.arch !== 'x64') return detectNativeArch();
  try {
    const { stdout } = await execFileAsync('/usr/sbin/sysctl', ['-in', 'sysctl.proc_translated'], {
      encoding: 'utf8', timeout: 1500, maxBuffer: 1024, windowsHide: true,
    });
    if (stdout.trim() === '1') return 'arm64';
    if (stdout.trim() === '0') return normalizedMachine();
  } catch { return normalizedMachine(); }
  return normalizedMachine();
}

function normalizedMachine(): string | undefined {
  try {
    const value = normalizeArch(osMachine());
    return value === 'unknown' ? undefined : value;
  } catch { return undefined; }
}

async function probeElectronGpu(): Promise<string | undefined> {
  try {
    const { app } = await withTimeout(import('electron'), 1200);
    type ElectronGpuInfo = { gpuDevice?: Array<{ active?: boolean; vendorId?: number; deviceId?: number }> };
    let info: ElectronGpuInfo;
    try { info = await withTimeout(app.getGPUInfo('basic') as Promise<ElectronGpuInfo>, 1000); }
    catch { info = await withTimeout(app.getGPUInfo('complete') as Promise<ElectronGpuInfo>, 800); }
    let rows = (info.gpuDevice ?? []).filter((row) => row.active !== false
      && Number.isInteger(row.vendorId) && Number.isInteger(row.deviceId));
    if (!rows.length) {
      try {
        info = await withTimeout(app.getGPUInfo('complete') as Promise<ElectronGpuInfo>, 800);
        rows = (info.gpuDevice ?? []).filter((row) => row.active !== false
          && Number.isInteger(row.vendorId) && Number.isInteger(row.deviceId));
      } catch { /* leave GPU absent if neither Electron probe can confirm it */ }
    }
    const summary = [...new Set(rows.map((row) => `${hex(row.vendorId!)}:${hex(row.deviceId!)}`))];
    return summary.length ? summary.join(', ') : undefined;
  } catch { return undefined; }
}

function withTimeout<T>(promise: Promise<T>, milliseconds: number): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('GPU information probe timed out')), milliseconds);
    timer.unref?.();
    promise.then(resolve, reject).finally(() => clearTimeout(timer));
  });
}

function hex(value: number): string {
  return `0x${value.toString(16).padStart(4, '0')}`;
}

function normalizeArch(value: string): string {
  const normalized = value.trim().toLowerCase();
  if (['x64', 'amd64', 'x86_64'].includes(normalized)) return 'x64';
  if (['arm64', 'aarch64'].includes(normalized)) return 'arm64';
  if (['x86', 'i386', 'i686'].includes(normalized)) return 'ia32';
  return 'unknown';
}

function recognizedArch(value: string): string | undefined {
  const normalized = normalizeArch(value);
  return normalized === 'unknown' ? undefined : normalized;
}

function collect(fields: string[], name: string, read: () => string | undefined): void {
  let value: string | undefined;
  try {
    value = read();
  } catch {
    // A refused or unsupported source omits only its own field.
    return;
  }
  if (value !== undefined && value !== '') fields.push(`${name}=${value}`);
}
