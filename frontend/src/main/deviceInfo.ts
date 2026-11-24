import { cpus, totalmem } from 'node:os';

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
}

export const defaultDeviceInfoSources: DeviceInfoSources = {
  platform: () => process.platform,
  os: () => process.getSystemVersion(),
  appArch: () => process.arch,
  cpu: () => cpus()[0]?.model,
  memoryGib: () => (totalmem() / 1024 ** 3).toFixed(1),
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
  collect(fields, 'cpu', () => sources.cpu());
  collect(fields, 'memory_gib', () => sources.memoryGib());
  return fields.join('; ');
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