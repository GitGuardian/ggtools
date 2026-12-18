# GitGuardian Tools

Welcome to the GitGuardian Tools Repository! Here, you'll find a collection of shared tools and scripts designed to enhance the experience of GitGuardian's customers.

Should you have any inquiries or need assistance, please don't hesitate to contact our [support team](mailto:support@gitguardian.com?subject=Inquiry+about+GitGuardian+Tools).

Below is a brief overview of the tools available in this repository:

| Tools | Description |
| :--- | :--- |
| [api-migration](./api-migration) | Facilitates the migration of incident remediation progress across different environments, including SaaS ↔ Self-Hosted, Self-Hosted ↔ Self-Hosted, and SaaS ↔ SaaS. |
| [endpoint-machine-scan-import](./endpoint-machine-scan-import) | Imports the machine-scan exports of servers that cannot reach GitGuardian (`ggshield machine submit --no-upload`) through the machine-scan upload API. One Python file, standard library only. |
| [ghes-installer](./ghes-installer) | Instructions and scripts to install on GitHub Enterprise Server automatically at scale. |
| [helm-pg-redis-poc](./helm-pg-redis-poc) | Helm values and install commands to deploy PostgreSQL and Redis for GitGuardian (PoC/testing only). Includes small/medium/large presets aligned with [Scaling](https://docs.gitguardian.com/self-hosting/management/infrastructure-management/scaling). |
| [helm-preflights](./helm-preflights) | Ensures GitGuardian requirements are met prior installation or upgrade via [Helm on existing clusters](https://docs.gitguardian.com/self-hosting/installation/installation-existing-helm) by conducting tests from both the local user and the Kubernetes cluster. |
| [honeytoken-tools](./honeytoken-tools) | Script to disseminate HoneTokens in your repositories via Pull Requests |
| [postgresql-16-upgrade](./postgresql-16-upgrade) | Helpers to enable the upgrade to Postgresql 16 in an earlier version of the embedded installer (archive?) |
| [risk-to-severity-mapping](./risk-to-severity-mapping) | Script to automate the mapping of risk scoring to severity. |
| [new-arch-migration](./new-arch-migration) | Assists in transitioning from the legacy GitGuardian architecture to the new architecture for Self-Hosted environments. |
| [secret-key-rotation](./secret-key-rotation) | Rotate the Database Encryption Secret Key. |
| [team-mapping-github-gitguardian](./team-mapping-github-gitguardian) | An example script using the GitHub and GitGuardian APIs to map GitHub Teams and the repositories they own to GitGuardian Teams and their perimeters. |
| [team-mapping-gitlab-gitguardian](./team-mapping-gitlab-gitguardian) | An example script using the Gitlab and GitGuardian APIs to map Gitlab Groups and the repositories they own to GitGuardian Teams and their perimeters. |
