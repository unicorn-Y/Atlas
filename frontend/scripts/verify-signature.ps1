# Verify the Authenticode status of a built Atlas installer.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File frontend/scripts/verify-signature.ps1 `
#     -InstallerPath frontend/windows-release/Atlas-0.1.1-Setup.exe -RequireSigned
#
# -RequireSigned makes the script fail unless the signature is valid. Without it
# an unsigned build is reported as a warning, which is the expected state when
# no certificate secret is configured.
param(
    [Parameter(Mandatory = $true)]
    [string]$InstallerPath,

    [switch]$RequireSigned
)

if (-not (Test-Path -LiteralPath $InstallerPath -PathType Leaf)) {
    throw "Installer not found: $InstallerPath"
}

$signature = Get-AuthenticodeSignature -FilePath $InstallerPath
$subject = if ($signature.SignerCertificate) { $signature.SignerCertificate.Subject } else { '<none>' }
Write-Host "Authenticode: $($signature.Status) | signer: $subject | file: $InstallerPath"

if ($RequireSigned -and $signature.Status -ne 'Valid') {
    throw "Expected a valid Authenticode signature but got '$($signature.Status)'."
}
if (-not $RequireSigned -and $signature.Status -eq 'NotSigned') {
    Write-Warning 'Installer is UNSIGNED (no signing certificate configured). Manual install only; the in-app updater rejects unsigned installers.'
}
