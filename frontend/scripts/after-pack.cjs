// electron-builder afterPack hook chain.
//
// Order matters: the icon hook rewrites Atlas.exe, so the runtime release
// manifest is written afterwards and hashes the final executable bytes.
const icon = require('./after-pack-icon.cjs');
const releaseManifest = require('./after-pack-release-manifest.cjs');

exports.default = async function afterPack(context) {
  await icon.default(context);
  await releaseManifest.default(context);
};