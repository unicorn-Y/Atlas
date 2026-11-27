import { readFileSync } from 'node:fs';
import { X509Certificate } from 'node:crypto';

type Env = Record<string, string | undefined>;
type CertificateLike = { data?: string; pem?: string };
export type CertificateVerifyDetails = {
  hostname?: string;
  certificate?: CertificateLike;
  verificationResult?: string;
  errorCode?: number;
};
export type CertificateVerifyCallback = (errorCode: number) => void;
export type DesktopSession = {
  setProxy?: (config: { proxyRules: string; proxyBypassRules: string }) => Promise<void> | void;
  setCertificateVerifyProc?: (
    listener: (request: CertificateVerifyDetails, callback: CertificateVerifyCallback) => void,
  ) => void;
};

const LOOPBACK_BYPASS = '127.0.0.1,localhost,<local>';

export function buildDesktopProxyConfig(env: Env = process.env): { proxyRules: string; proxyBypassRules: string } {
  const proxy = env.ATLAS_PROXY?.trim() || env.HTTPS_PROXY?.trim() || env.https_proxy?.trim()
    || env.HTTP_PROXY?.trim() || env.http_proxy?.trim() || env.ALL_PROXY?.trim() || env.all_proxy?.trim();
  const noProxy = env.NO_PROXY ?? env.no_proxy ?? '';
  const bypass = [...new Set([...noProxy.split(',').map((part) => part.trim()).filter(Boolean), ...LOOPBACK_BYPASS.split(',')])].join(',');
  if (!proxy) return { proxyRules: '', proxyBypassRules: bypass };
  try {
    const parsed = new URL(proxy.includes('://') ? proxy : `http://${proxy}`);
    if (!['http:', 'https:', 'socks4:', 'socks5:'].includes(parsed.protocol)) throw new Error('unsupported proxy protocol');
    return { proxyRules: `${parsed.protocol.slice(0, -1)}=${parsed.host}`, proxyBypassRules: bypass };
  } catch {
    return { proxyRules: '', proxyBypassRules: bypass };
  }
}

export function loadExtraCertificates(env: Env = process.env, readFile: (file: string) => string = (file) => readFileSync(file, 'utf8')): X509Certificate[] {
  const paths = [env.ATLAS_EXTRA_CA_CERTS, env.NODE_EXTRA_CA_CERTS, env.SSL_CERT_FILE]
    .filter((value): value is string => Boolean(value?.trim()));
  const certificates: X509Certificate[] = [];
  for (const file of new Set(paths)) {
    let text: string;
    try { text = readFile(file); } catch { continue; }
    for (const match of text.matchAll(/-----BEGIN CERTIFICATE-----[\s\S]*?-----END CERTIFICATE-----/g)) {
      try { certificates.push(new X509Certificate(match[0])); } catch { /* Ignore malformed PEM blocks. */ }
    }
  }
  return certificates;
}

function verifyWithConfiguredCa(details: CertificateVerifyDetails, roots: X509Certificate[], now = Date.now()): boolean {
  const hostname = details.hostname?.trim();
  const data = details.certificate?.data ?? details.certificate?.pem;
  if (!hostname || !data || roots.length === 0) return false;
  let leaf: X509Certificate;
  try { leaf = new X509Certificate(data); } catch { return false; }
  if (now < Date.parse(leaf.validFrom) || now > Date.parse(leaf.validTo)) return false;
  if (!leaf.checkHost(hostname)) return false;
  return roots.some((root) => {
    try {
      return now >= Date.parse(root.validFrom) && now <= Date.parse(root.validTo)
        && leaf.checkIssued(root) && leaf.verify(root.publicKey);
    } catch { return false; }
  });
}

export function applyDesktopNetworkPolicy(session: DesktopSession | null | undefined, env: Env = process.env): void {
  if (!session) return;
  const proxyConfig = buildDesktopProxyConfig(env);
  if (session.setProxy) void Promise.resolve(session.setProxy(proxyConfig)).catch(() => undefined);
  const roots = loadExtraCertificates(env);
  if (!session.setCertificateVerifyProc || roots.length === 0) return;
  session.setCertificateVerifyProc((details, callback) => {
    // Keep Chromium's normal trust decision for public/system CAs. Only replace a
    // failing default verification when the supplied CA validates the peer strictly.
    if (details.errorCode === 0 || details.verificationResult === 'net::OK') {
      callback(0);
      return;
    }
    callback(verifyWithConfiguredCa(details, roots) ? 0 : -3);
  });
}
