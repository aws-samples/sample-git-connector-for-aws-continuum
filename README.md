# Git connector for AWS Continuum

English | [中文](README_zh.md)

Scan code hosted on **Gitee**, **Alibaba Cloud Yunxiao Codeup** or **AWS CodeCommit** with [AWS Continuum](https://aws.amazon.com/continuum/) code vulnerabilities, and turn the patches Continuum generates into branches and pull/merge requests on the source platform.

Continuum integrates natively with GitHub, GitLab and Amazon S3. This sample uses the **S3 integration**: it pulls registered repositories on a schedule, uploads changed code to S3, starts a scan, and writes each delivered patch back to the source platform.

**First deployment:** open [`DEPLOY.html`](DEPLOY.html) in a browser ([中文版](DEPLOY_zh.html)) for step-by-step instructions, troubleshooting and cleanup.

> **Before you use it:** source code is uploaded to an S3 bucket in your AWS account in a US Region (us-east-1 or us-west-2) and scanned by AWS Continuum. This is sample code for demonstration and learning. It is not intended for production use as is: review and test it against your own security, compliance and operational requirements first.

## Architecture

![Architecture: repo-sync pulls Gitee or Codeup code into S3 for AWS Continuum; patch-to-pr turns delivered patches into PRs](docs/architecture.drawio.png)

## Supported platforms

| `--platform` | Write-back | Clone URLs |
|---|---|---|
| `gitee` | Branch + pull request, opened automatically | `https://gitee.com/...`; private deployments: `--platform gitee --api-base https://<host>/api/v5` |
| `codeup` | Branch + merge request, opened automatically | `https://codeup.aliyun.com/...` and `https://<org>-<region>.devops.aliyuncs.com/codeup/...` |
| `codecommit` | Branch + pull request, opened automatically. No token: IAM roles, see [`DEPLOY.html`](DEPLOY.html) | `https://git-codecommit.<region>.amazonaws.com/v1/repos/<name>` or `codecommit::<region>://<name>`, any commercial Region of the deployment's account |

## Quick start

Prerequisites: an AWS account, AWS CLI v2 with `aws continuum` support, git, zip and Python 3, with administrator credentials. [AWS CloudShell](https://aws.amazon.com/cloudshell/) has all of these.

```bash
scripts/install.sh            # asks for parameters, deploys, stores credentials, creates the Continuum environment
# confirm the SNS email subscription
scripts/register-repo.sh https://gitee.com/my-org/repo-a.git --scan-now
scripts/status.sh             # check results after about 20 minutes
```

`install.sh` is safe to re-run. Add `--allowed-domain <domain>` on the first install if builds need a private package registry.

For AWS CodeCommit:

```bash
scripts/install.sh --skip-credentials   # CodeCommit needs no token
scripts/register-repo.sh https://git-codecommit.us-east-1.amazonaws.com/v1/repos/my-repo --scan-now
scripts/status.sh
```

## Credentials

Tokens are stored in the Secrets Manager secret `<ProjectName>/git-credentials`. Use the script rather than editing the secret:

```bash
scripts/set-credentials.sh gitee <username> --check <clone URL>         # Gitee username + private token
scripts/set-credentials.sh codeup <login account> --check <clone URL>   # Codeup login account + personal access token
scripts/set-credentials.sh gitee <username> --repo repo-a               # credentials for one repository only
scripts/set-credentials.sh --webhook wecom '<webhook URL>'              # optional: dingtalk / feishu / none
scripts/set-credentials.sh --show
```

Tokens need to read the repository, push branches and open PRs/MRs; they do not need merge permission. For Codeup that is 代码仓库 (Code repository) and 合并请求 (Merge requests), both read/write; without the second, the branch is still pushed and the notification asks you to open the merge request by hand. The Codeup login account is the 登录账号 on 个人设置 → 个人信息.

## Day-to-day operations

```bash
scripts/register-repo.sh <clone URL> [--name N] [--branch B] [--exclude PATH] [--scan-now]
aws codebuild start-build --project-name <ProjectName>-repo-sync --region us-east-1      # pull and scan now
aws codebuild start-build --project-name <ProjectName>-repo-sync --region us-east-1 \
  --environment-variables-override name=FORCE_SCAN,value=1,type=PLAINTEXT                # scan even if nothing changed
scripts/status.sh
```

`SyncSchedule` sets when repo-sync runs (default: daily at 02:00 Beijing time); leave it empty to run only on demand. A scan runs only when a registered repository has new commits.

## Write-back safety controls

Modeled on Continuum's native GitLab integration:

- **Private repositories only.** Before each write-back, patch-to-pr reads the repository visibility from the platform API and stops unless it is private (`internal` / organization-visible counts as public).
- Patches must not touch CI/CD configuration (`.github/`, `.gitlab-ci.yml`, `.workflow/`, `Jenkinsfile`, `buildspec.yml`, …), symlinks, submodules or binary files, or paths outside the repository. Add paths with the `ExtraDenyPaths` parameter.
- Only new `continuum/<issueId>` branches are pushed. The target branch is never pushed and nothing is merged.
- Commit and PR titles carry `[skip ci]`.
- A patch that fails one of these checks is not written back; a notification gives the reason and the patch's S3 location.

Each IAM role can read and write objects only under the bucket prefixes it needs; no role can modify the write-back code in `tooling/`. The Continuum integration role trusts only `continuum.amazonaws.com`, on the condition that it presents the `ExternalId` from `params.env` (generated by `install.sh`). Treat that value as a secret: `params.env` is in `.gitignore`; do not commit or share it.

## Code platforms with an IP allowlist

Continuum never connects to the code platform; the two CodeBuild projects do. Deploy with `FixedEgressIp=true` (`install.sh` asks) to give them one fixed outbound address:

- Both projects run in a private subnet and leave through a NAT gateway with one Elastic IP. Add the stack output `EgressIp` to the platform's allowlist.
- The address is kept while the option stays on; turning it off releases it.
- Cost in us-east-1: $0.045 per NAT gateway hour (about $33 per month) plus $0.045 per GB, and the public IPv4 address charge. See [Amazon VPC pricing](https://aws.amazon.com/vpc/pricing/).

`set-credentials.sh --check` and `register-repo.sh` contact the platform from where you run them, so run them from an allowed network.

## Known limitations

- Each environment runs **one scan at a time** and holds up to **10 repositories** by default; each registered repository is uploaded and scanned as its own repository.
- Continuum does not track PRs created this way, so an unfixed vulnerability is reported again with a new issue on the next scan.
- Keep `EncryptionMode=SSE-S3`: Continuum cannot deliver patches to a bucket encrypted with a customer managed KMS key.
- Codeup: Yunxiao Flow ignores `[skip ci]`, so limit Flow triggers to your main branch.
- CodeCommit: CodePipeline and EventBridge rules ignore `[skip ci]`. A pipeline whose CodeCommit source watches one branch is not triggered by `continuum/*` branches; check rules that match every branch.
- CodeCommit: only repositories in the deployment's own AWS account. Repositories in another account (which would need a role to assume there) and in China (`amazonaws.com.cn`) or GovCloud Regions are not supported: Continuum runs only in us-east-1 and us-west-2, so the stack is in the `aws` partition, and IAM credentials do not work across partitions. `register-repo.sh` refuses such URLs.
- CodeCommit: a repository can belong to one deployment at a time (one `continuum-connector` tag value).
- The code platform must have a public address; platforms reachable only from a private network are not supported. A platform behind an IP allowlist works, see "Code platforms with an IP allowlist".

## Cost

You pay for AWS Continuum code vulnerabilities (a monthly fee per protected lines of code plus usage-based inference; see [pricing](https://aws.amazon.com/continuum/pricing/)) and for small amounts of S3, CodeBuild, Secrets Manager, SNS, SQS, EventBridge and CloudWatch Logs. Use `register-repo.sh --exclude` to leave test fixtures and vendored code out of the scan.

## Cleanup

See the Cleanup section of [`DEPLOY.html`](DEPLOY.html): delete the Continuum environment and integration, delete the stack, then empty and delete the retained S3 bucket.

## Development

```bash
python3 -m unittest discover -s tests -v
uvx cfn-lint template.yaml   # uvx ships with uv: https://docs.astral.sh/uv/
```

## Security

See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for more information.

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
