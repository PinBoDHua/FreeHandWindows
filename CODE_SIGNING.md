# Code signing policy

Freehand for Windows is a community port of [microsoft/FreeHand](https://github.com/microsoft/FreeHand).
[PinBoDHua/FreeHandWindows](https://github.com/PinBoDHua/FreeHandWindows) maintains the Windows build and
distributes it independently of Microsoft under the [MIT license](port/LICENSE).

## First Windows preview

The first [preview release](https://github.com/PinBoDHua/FreeHandWindows/releases) is **unsigned**.
Windows may report an unknown publisher. Neither Microsoft nor SignPath has signed this preview.
The project is preparing to request a review by [SignPath Foundation](https://signpath.org/terms).
No certificate or approval has been granted.

Before running a download, compare the file name and SHA-256 hash with the release's `SHA256SUMS-windows.txt`.
For example, run these commands in PowerShell in the download directory.

```powershell
Get-FileHash -Algorithm SHA256 -Path .\Freehand-*.exe
Get-AuthenticodeSignature -FilePath .\Freehand-*.exe | Format-Table Path, Status
```

Expect `NotSigned` for the preview installers and portable executables. A checksum can detect a corrupt download.
It cannot authenticate the publisher. If a checksum differs, stop and report the discrepancy to the maintainer.

## Proposed signing responsibilities

The repository owner [PinBoDHua](https://github.com/PinBoDHua) maintains the Windows port and is the proposed
reviewer of contributions and approver for future signing requests. This repository has no active SignPath workflow.
Before enabling signing, confirm the roles, multi-factor authentication and eligibility of this modified upstream
project with the Foundation.

For future signed builds, review changes to source, dependencies, build scripts and workflows. Require a successful
[CI run](.github/workflows/ci.yml) for the exact release commit. Each signing request requires manual approval.
Check the repository, commit, workflow, file names, product metadata and versions before approving. Only the port's
own binaries are candidates for signing. Bundled third-party files retain their original attribution and signatures.
Verify signatures and timestamps on the returned files and generate checksums from the final bytes.

## Privacy

Freehand saves settings, sessions, drafts and authentication data locally. It sends prompts, selected attachments,
relevant context and tool results to the configured model service. Tools can run commands with the user's permissions,
read files and access the network. Review the [security model](port/docs/security.md) before opening a project.
Freehand sends no usage analytics.

The desktop app checks GitHub Releases for updates. See
[GitHub's privacy statement](https://docs.github.com/en/site-policy/privacy-policies/github-privacy-statement).
A manual `freehand models --sync` can contact the configured catalog, which defaults to
[models.dev](https://models.dev/). Opening a link contacts its destination. The privacy terms of the services you
configure apply to their requests, including model providers, MCP servers and editor integrations. Examples include
[OpenAI](https://openai.com/policies/privacy-policy/), [Anthropic](https://www.anthropic.com/legal/privacy) and
[Google](https://policies.google.com/privacy). See the [third-party notices](port/THIRD_PARTY_NOTICES.md).
