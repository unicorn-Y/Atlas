// electron-builder config for Atlas Windows releases.
//
// `frontend/package.json` keeps the canonical build description; this wrapper
// clones it so signing can stay conditional on the environment instead of
// being hard-coded in package.json.
//
// Signing is enabled only when certificate material is present. When it is not,
// the build proceeds with `signExecutable: false` and prints an explicit skip
// message. Nothing here fakes a signature: the updater in
// `frontend/src/main/releaseUpdate.ts` rejects unsigned installers, so an
// unsigned build is a local/manual-install artifact only.
'use strict';

const base = require('./package.json').build;
const { resolveWindowsSigning, SKIP_MESSAGE } = require('./scripts/signing-config.cjs');

const signing = resolveWindowsSigning();
const config = structuredClone(base);
config.win = { ...config.win };
delete config.win.signAndEditExecutable;

if (signing.enabled) {
  config.win.signExecutable = true;
  config.win.signtoolOptions = {
    signingHashAlgorithms: ['sha256'],
    rfc3161TimeStampServer: 'http://timestamp.digicert.com',
  };
  if (signing.certificateFile) {
    config.win.signtoolOptions.certificateFile = signing.certificateFile;
  }
  if (signing.certificatePassword) {
    config.win.signtoolOptions.certificatePassword = signing.certificatePassword;
  }
  if (signing.publisherName) {
    config.win.signtoolOptions.publisherName = signing.publisherName;
  }
  // A configured certificate is a promise: fail the build instead of silently
  // producing unsigned artifacts when signtool rejects the input.
  config.forceCodeSigning = true;
  console.log(
    `[electron-builder] Windows Authenticode signing enabled via ${signing.credentialSource}` +
      (signing.publisherName ? ` (publisher: ${signing.publisherName})` : ''),
  );
} else {
  config.win.signExecutable = false;
  config.forceCodeSigning = false;
  console.log(SKIP_MESSAGE);
}

module.exports = config;
