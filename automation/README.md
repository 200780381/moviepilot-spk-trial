# Allowlisted Synology package automation

GitHub Actions checks upstream stable versions every six hours and supports manual runs.
The initial allowlist is MoviePilot and Tailscale; additions require explicit policy and build-rule changes.

- MoviePilot: reuse the project's spksrc-based x86_64 / DSM 7.2 baseline build.
- Tailscale: download the unmodified official stable DSM 7 / x86_64 SPK and verify its official SHA256.
- Each package/version has an immutable Release with the SPK, manifest.json and SHA256SUMS.
- Published releases are never automatically deleted or overwritten. Incomplete drafts can be retried.
- Only the publication job has repository write permission. No NAS credentials are sent to GitHub.
- A self-hosted package feed can pull these releases using its own allowlist and update its index.
- This workflow does not install or upgrade applications on a NAS.

The legacy trial workflow remains available for manual diagnostics. Bootstrap reuse is restricted to the
verified MoviePilot 3.2.18 artifact from run 46641506494 and its original source commit.

Build success and metadata checks do not establish runtime compatibility with every DSM version.
Upstream software and packaging retain their original licenses; provenance is recorded in each manifest.
