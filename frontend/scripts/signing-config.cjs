// Windows Authenticode signing configuration shared by electron-builder config
// and the afterSign manifest hook.
//
// Environment contract (placeholders only — never commit real certificate material):
//   ATLAS_WIN_CERT_FILE       path to a .pfx file (local builds / CI runner temp file)
//   ATLAS_WIN_CERT_PASSWORD   password for that .pfx
//   ATLAS_WIN_PUBLISHER_NAME  certificate subject CN expected in the signature
//
// electron-builder's native variables are also accepted:
//   WIN_CSC_LINK / CSC_LINK           path, URL, or base64-encoded certificate
//   WIN_CSC_KEY_PASSWORD / CSC_KEY_PASSWORD
//
// If none of the certificate variables are set the build is explicitly unsigned:
// the config logs a skip message and never fabricates a signature.
'use strict';

const ENV_NAMES = Object.freeze({
  certificateFile: ['ATLAS_WIN_CERT_FILE'],
  certificateLink: ['WIN_CSC_LINK', 'CSC_LINK'],
  certificatePassword: ['ATLAS_WIN_CERT_PASSWORD', 'WIN_CSC_KEY_PASSWORD', 'CSC_KEY_PASSWORD'],
  publisherName: ['ATLAS_WIN_PUBLISHER_NAME'],
});

const SKIP_MESSAGE =
  '[electron-builder] Windows Authenticode signing skipped: set ATLAS_WIN_CERT_FILE ' +
  '(or WIN_CSC_LINK/CSC_LINK) and ATLAS_WIN_CERT_PASSWORD. Artifacts will be UNSIGNED.';

function readFirst(env, names) {
  for (const name of names) {
    const value = env[name];
    if (typeof value === 'string' && value.trim() !== '') return value.trim();
  }
  return '';
}

/**
 * Resolve signing inputs from the environment.
 *
 * `certificateFile` is only set when ATLAS_WIN_CERT_FILE is present; CSC_LINK
 * values (which may be base64 or a URL) are left for electron-builder itself.
 */
function resolveWindowsSigning(env = process.env) {
  const certificateFile = readFirst(env, ENV_NAMES.certificateFile);
  const certificateLink = readFirst(env, ENV_NAMES.certificateLink);
  const certificatePassword = readFirst(env, ENV_NAMES.certificatePassword);
  const publisherName = readFirst(env, ENV_NAMES.publisherName);
  const enabled = Boolean(certificateFile || certificateLink);
  let credentialSource = null;
  if (certificateFile) credentialSource = 'ATLAS_WIN_CERT_FILE';
  else if (certificateLink) credentialSource = env.WIN_CSC_LINK ? 'WIN_CSC_LINK' : 'CSC_LINK';
  return {
    enabled,
    credentialSource,
    certificateFile,
    certificatePassword,
    publisherName,
  };
}

module.exports = { resolveWindowsSigning, SKIP_MESSAGE };
