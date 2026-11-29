# Desktop stable release secret inventory

Candidate builds are unsigned and require no secrets. A public stable release is
blocked unless the release environment provides every applicable signing value.
Values must stay in GitHub environment secrets and must never be committed.

- `DESKTOP_ED25519_PRIVATE_KEY_B64` - signs the canonical release manifest.
- `DESKTOP_ED25519_KEY_ID` - public identifier written into the manifest.
- `DESKTOP_ED25519_PUBLIC_KEY_B64` - public raw Ed25519 key embedded in stable agents.
- `WINDOWS_CODESIGN_CERT_PFX_B64` - Authenticode certificate bundle.
- `WINDOWS_CODESIGN_CERT_PASSWORD` - certificate import password.
- `WINDOWS_CODESIGN_SUBJECT` - expected public certificate subject for update verification.
- `APPLE_INSTALLER_CERT_P12_B64` - Developer ID Installer certificate bundle.
- `APPLE_INSTALLER_CERT_PASSWORD` - certificate import password.
- `APPLE_APPLICATION_CERT_P12_B64` - Developer ID Application certificate bundle.
- `APPLE_APPLICATION_CERT_PASSWORD` - application certificate import password.
- `APPLE_APPLICATION_SIGNING_IDENTITY` - Developer ID Application identity.
- `APPLE_SIGNING_IDENTITY` - Developer ID Installer identity.
- `APPLE_NOTARY_KEY_ID` - App Store Connect API key identifier.
- `APPLE_NOTARY_ISSUER_ID` - App Store Connect API issuer identifier.
- `APPLE_NOTARY_PRIVATE_KEY_B64` - App Store Connect API private key.
- `LINUX_PACKAGE_SIGNING_PRIVATE_KEY_B64` - package repository signing key.
- `LINUX_PACKAGE_SIGNING_PUBLIC_KEY_B64` - public key embedded in the Linux agent.
- `LINUX_PACKAGE_SIGNING_KEY_ID` - public signing key identifier.

## Windows signer

Public certificate authorities stopped giving code-signing certificates as a
file on 2023-06-01. The private key must now stay on certified hardware or in
a cloud signing service. The stable run therefore has an input
`windows_signer`:

- `artifact-signing` (default): Microsoft Artifact Signing. The runner signs
  in to Azure with a short-lived GitHub identity token, so no certificate file
  and no Azure password is stored. It needs these values:
  `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`,
  `WINDOWS_ARTIFACT_SIGNING_ENDPOINT`, `WINDOWS_ARTIFACT_SIGNING_ACCOUNT`,
  `WINDOWS_ARTIFACT_SIGNING_PROFILE`, and `WINDOWS_CODESIGN_SUBJECT`.
- `pfx`: a certificate file bought before that date. It needs
  `WINDOWS_CODESIGN_CERT_PFX_B64`, `WINDOWS_CODESIGN_CERT_PASSWORD`, and
  `WINDOWS_CODESIGN_SUBJECT`.

With either signer the job then checks that the agent binary and the installer
both carry a valid signature whose publisher contains
`WINDOWS_CODESIGN_SUBJECT`.

## Windows-only release

The owner chose a Windows-first release on 2026-11-29. Start the stable run
with `platforms` set to `windows`. That run needs the 3 `DESKTOP_ED25519_*`
values and the values of the chosen Windows signer (see the section above).
With the `pfx` signer that is 6 values; with `artifact-signing` it is 10.

The macOS and Linux jobs do not run. The signed manifest lists the Windows
installer only, so an agent on macOS or Linux refuses that release. With
`platforms` set to `all`, the run still needs all 18 values and all three
platform jobs.

The corresponding Ed25519 public key and platform signer identities are public
release metadata, not secrets. Pin them in the distributed agent before stable
updates are enabled.
