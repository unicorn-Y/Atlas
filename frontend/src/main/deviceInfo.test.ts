import { describe, expect, it } from 'vitest';
import type { DeviceInfoSources } from './deviceInfo.js';
import { readDeviceInfo, readHostDeviceInfo } from './deviceInfo.js';

function sources(overrides: Partial<DeviceInfoSources> = {}): DeviceInfoSources {
  return {
    platform: () => 'win32',
    os: () => '10.0.26100',
    appArch: () => 'x64',
    cpu: () => 'Synthetic CPU @ 4.00GHz',
    memoryGib: () => '32.0',
    ...overrides,
  };
}

describe('device info', () => {
  it('formats DSH-aligned name=value fields in order', () => {
    expect(readDeviceInfo(sources())).toBe('platform=win32; os=10.0.26100; app_arch=x64; cpu=Synthetic CPU @ 4.00GHz; memory_gib=32.0');
  });

  it('omits a field whose source fails or is empty instead of fabricating it', () => {
    const result = readDeviceInfo(sources({
      os: () => { throw new Error('sysinfo refused'); },
      cpu: () => undefined,
      memoryGib: () => '',
    }));
    expect(result).toBe('platform=win32; app_arch=x64');
    expect(result).not.toContain('os=');
    expect(result).not.toContain('cpu=');
    expect(result).not.toContain('memory_gib=');
  });

  it('never includes identifying machine or user fields', () => {
    const result = readDeviceInfo(sources());
    for (const forbidden of ['hostname=', 'username=', 'serial=', 'user=']) expect(result).not.toContain(forbidden);
  });

  it('reports real process/native architecture and GPU fields when supplied', () => {
    expect(readDeviceInfo(sources({ processArch: () => 'ia32', nativeArch: () => 'x64', gpu: () => 'NVIDIA RTX' })))
      .toContain('app_arch=x64; process_arch=ia32; native_arch=x64');
    expect(readDeviceInfo(sources({ gpu: () => 'NVIDIA RTX' }))).toContain('gpu=NVIDIA RTX');
  });

  it('omits failed architecture and GPU probes instead of inventing values', () => {
    const value = readDeviceInfo(sources({ processArch: () => { throw Error('denied'); }, nativeArch: () => undefined, gpu: () => '' }));
    expect(value).not.toMatch(/process_arch=|native_arch=|gpu=/);
  });

  it('loads GPU details asynchronously without blocking the synchronous formatter', async () => {
    const gpuProbe = async () => '0x10de:0x2684';
    await expect(readHostDeviceInfo(sources({ nativeArch: () => 'x64' }), gpuProbe))
      .resolves.toContain('gpu=0x10de:0x2684');
  });
});
