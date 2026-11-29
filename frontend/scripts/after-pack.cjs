// electron-builder afterPack hook chain.
//
// Order matters: the icon hook rewrites Atlas.exe, so the runtime release
// manifest is written afterwards and hashes the packed executable bytes.
// If Authenticode signing is enabled, electron-builder signs after this hook;
// scripts/after-sign.cjs then rewrites the runtime manifest from the signed bytes.
const icon = require('./after-pack-icon.cjs');
const releaseManifest = require('./after-pack-release-manifest.cjs');

exports.default = async function afterPack(context) {
  await icon.default(context);
  await releaseManifest.default(context);
};