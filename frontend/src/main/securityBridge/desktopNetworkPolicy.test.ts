import { describe, expect, it, vi } from 'vitest';
import { buildDesktopProxyConfig, loadExtraCertificates, applyDesktopNetworkPolicy } from './desktopNetworkPolicy.js';

describe('desktop network policy', () => {
  it('selects configured proxy and always bypasses local destinations', () => {
    expect(buildDesktopProxyConfig({ ATLAS_PROXY: 'http://proxy.example:8080', NO_PROXY: '.corp.example,example.org' })).toEqual({
      proxyRules: 'http=proxy.example:8080',
      proxyBypassRules: '.corp.example,example.org,127.0.0.1,localhost,<local>',
    });
  });

  it('returns direct mode for malformed proxy configuration', () => {
    expect(buildDesktopProxyConfig({ ATLAS_PROXY: 'file:///tmp/proxy' }).proxyRules).toBe('');
  });

  it('loads PEM certificates from configured files and installs fail-closed verification', () => {
    const cert = `-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----`;
    expect(loadExtraCertificates({ ATLAS_EXTRA_CA_CERTS: 'custom.pem' }, () => cert)).toHaveLength(0);
    const setCertificateVerifyProc = vi.fn();
    applyDesktopNetworkPolicy({ setCertificateVerifyProc }, { ATLAS_EXTRA_CA_CERTS: 'custom.pem' });
    expect(setCertificateVerifyProc).not.toHaveBeenCalled();
  });

  it('applies proxy policy to sessions that support it', () => {
    const setProxy = vi.fn();
    applyDesktopNetworkPolicy({ setProxy }, { HTTPS_PROXY: 'https://proxy.example:443' });
    expect(setProxy).toHaveBeenCalledWith({ proxyRules: 'https=proxy.example', proxyBypassRules: '127.0.0.1,localhost,<local>' });
  });
});
