# Git connector for AWS Continuum

[English](README.md) | 中文

让托管在 **Gitee**、**阿里云云效 Codeup** 或 **AWS CodeCommit** 上的代码使用 [AWS Continuum](https://aws.amazon.com/continuum/) 代码漏洞扫描，并把 Continuum 生成的补丁自动变成源平台上的分支和 PR/MR。

Continuum 原生只支持 GitHub、GitLab 和 Amazon S3。本方案使用 **S3 集成**：定时拉取已登记的仓库，把有变化的代码上传到 S3 并发起扫描，再把投递回来的补丁写回源平台。

**第一次部署**：用浏览器打开 [`DEPLOY_zh.html`](DEPLOY_zh.html)，里面有分步操作、排错和卸载说明。

> **使用前请确认**：源码会上传到你的 AWS 账号在美国 Region（us-east-1 或 us-west-2）的 S3 桶，由 AWS Continuum 扫描。本项目是用于演示和学习的示例代码，不能直接用于生产环境，使用前请按你自己的安全、合规和运维要求审查并测试。

## 架构

![架构图：repo-sync 把 Gitee / Codeup 代码拉到 S3 供 AWS Continuum 扫描，patch-to-pr 把投递的补丁变成 PR](docs/architecture.drawio.png)

1. EventBridge 定时规则启动 repo-sync（默认每天北京时间 02:00，也可手动运行）
2. repo-sync 用 Secrets Manager 里的令牌，通过 HTTPS clone 所有已登记仓库
3. 有新提交的仓库打包到 `code/`，CI 文件放 `context/`，登记状态在 `meta/`
4. 有变化时，repo-sync 发起一次 Continuum 扫描
5. Continuum 读取 `code/`、`context/`，把每个补丁写到 `continuum-patches/`
6. S3 事件经 EventBridge 启动 patch-to-pr
7. patch-to-pr 检查补丁并确认仓库是私有的，推送 `continuum/<issueId>` 分支，并在 Gitee 上建 PR、在 Codeup 上建 MR
8. 通过邮件和可选的企业微信 / 钉钉 / 飞书机器人通知，由人工评审合并

## 支持的平台

| `--platform` | 回写方式 | 克隆地址 |
|---|---|---|
| `gitee` | 推分支并自动建 PR | `https://gitee.com/...`；私有化部署加 `--platform gitee --api-base https://<域名>/api/v5` |
| `codeup` | 推分支并自动建 MR | `https://codeup.aliyun.com/...` 和 `https://<组织>-<地域>.devops.aliyuncs.com/codeup/...` |
| `codecommit` | 推分支并自动建 PR。不用令牌，用 IAM 角色，见 [`DEPLOY_zh.html`](DEPLOY_zh.html) | `https://git-codecommit.<region>.amazonaws.com/v1/repos/<名称>` 或 `codecommit::<region>://<名称>`，部署所在账号的任意商业 Region |

## 快速开始

前提：AWS 账号；AWS CLI v2（需支持 `aws continuum`）、git、zip、Python 3；管理员凭证。[AWS CloudShell](https://aws.amazon.com/cloudshell/) 都已具备。

```bash
scripts/install.sh            # 问答式：填参数、部署、写凭证、创建 Continuum 环境
# 确认 SNS 邮件订阅
scripts/register-repo.sh https://gitee.com/my-org/repo-a.git --scan-now
scripts/status.sh             # 约 20 分钟后查看结果
```

`install.sh` 可以重复执行。构建需要访问私有依赖源时，首次安装加 `--allowed-domain <域名>`。

使用 AWS CodeCommit 时：

```bash
scripts/install.sh --skip-credentials   # CodeCommit 不用令牌
scripts/register-repo.sh https://git-codecommit.us-east-1.amazonaws.com/v1/repos/my-repo --scan-now
scripts/status.sh
```

## 凭证

令牌保存在 Secrets Manager 的 `<ProjectName>/git-credentials` 里，用脚本维护，不要手改：

```bash
scripts/set-credentials.sh gitee <用户名> --check <克隆地址>       # Gitee 用户名 + 私人令牌
scripts/set-credentials.sh codeup <登录账号> --check <克隆地址>    # 云效登录账号 + 个人访问令牌
scripts/set-credentials.sh gitee <用户名> --repo repo-a            # 只给某个仓库用的凭证
scripts/set-credentials.sh --webhook wecom '<Webhook 地址>'        # 可选：dingtalk / feishu / none
scripts/set-credentials.sh --show
```

令牌需要读仓库、推分支、建 PR/MR 的权限，不需要合并权限。云效令牌对应“代码仓库：读写”和“合并请求：读写”；缺后一项时仍会推分支，并通知你手动建 MR。云效的登录账号在“个人设置 → 个人信息”页面，不是昵称。

## 日常使用

```bash
scripts/register-repo.sh <克隆地址> [--name 名称] [--branch 分支] [--exclude 路径] [--scan-now]
aws codebuild start-build --project-name <ProjectName>-repo-sync --region us-east-1      # 立即拉取并扫描
aws codebuild start-build --project-name <ProjectName>-repo-sync --region us-east-1 \
  --environment-variables-override name=FORCE_SCAN,value=1,type=PLAINTEXT                # 代码没变也扫
scripts/status.sh
```

参数 `SyncSchedule` 决定 repo-sync 的运行时间（默认每天北京时间 02:00），留空表示只手动运行。只有已登记的仓库有新提交时才会扫描。

## 补丁回写的安全控制

参照 Continuum 原生 GitLab 集成的做法：

- **只回写私有仓库**：每次回写前，patch-to-pr 都会通过平台 API 查询仓库可见性，不是私有就停下（企业内公开、组织内公开都按公开处理）
- 补丁不能修改 CI/CD 配置（`.github/`、`.gitlab-ci.yml`、`.workflow/`、`Jenkinsfile`、`buildspec.yml` 等）、软链接、子模块、二进制文件，也不能越出仓库目录。可用参数 `ExtraDenyPaths` 追加路径
- 只推新的 `continuum/<issueId>` 分支，从不推目标分支，从不合并
- 提交和 PR 标题带 `[skip ci]`
- 没通过上述检查的补丁不会回写，并会发通知说明原因，附上补丁的 S3 地址

每个 IAM 角色只能读写自己需要的桶前缀下的对象，没有任何角色能修改 `tooling/` 里的回写程序。Continuum 集成角色只信任 `continuum.amazonaws.com`，条件是带上 `params.env` 里的 `ExternalId`（由 `install.sh` 生成）。请把这个值当作密钥：`params.env` 已在 `.gitignore` 里，不要提交或分享。

## IP 白名单支持

Continuum 不直接连接代码平台，访问平台的是两个 CodeBuild 项目。代码平台启用了 IP 白名单时，部署时设 `FixedEgressIp=true`（`install.sh` 会问），给它们一个固定的出口地址：

- 两个项目运行在私有子网里，经一个绑定弹性 IP 的 NAT 网关出网。把 stack 输出 `EgressIp` 加进平台的白名单。
- 选项一直开着时地址不变；关掉会释放这个地址。
- us-east-1 的费用：NAT 网关每小时 $0.045（每月约 $33），流量每 GB $0.045，另加公有 IPv4 地址费用。见 [Amazon VPC 定价](https://aws.amazon.com/vpc/pricing/)。

`set-credentials.sh --check` 和 `register-repo.sh` 是从运行脚本的机器访问平台，请在白名单内的网络里运行。

## 已知限制

- 每个 environment 同一时间只能有**一个扫描**，默认最多 **10 个仓库**；每个登记的仓库都作为一个独立的仓库上传和扫描。
- Continuum 不跟踪这种方式建的 PR，没修复的漏洞在下次扫描时会以新 issue 再报一次。
- 请保持 `EncryptionMode=SSE-S3`：桶用客户管理的 KMS 密钥加密时，Continuum 无法投递补丁。
- 云效：云效 Flow 不认 `[skip ci]`，请把 Flow 的触发分支限制为主分支。
- CodeCommit：CodePipeline 和 EventBridge 规则不认 `[skip ci]`。CodeCommit 源只监听一个分支的流水线不会被 `continuum/*` 分支触发；请检查匹配所有分支的规则。
- CodeCommit：只支持部署所在 AWS 账号里的仓库。其他账号的仓库（需要去那个账号扮演角色）不支持；中国区（`amazonaws.com.cn`）和 GovCloud Region 也不支持：Continuum 只在 us-east-1 和 us-west-2，stack 在 `aws` 分区，而 IAM 凭证不能跨分区使用。`register-repo.sh` 会拒绝这类地址。
- CodeCommit：一个仓库同一时间只能属于一个部署（标签 `continuum-connector` 只有一个值）。
- 代码平台必须有公网地址，只能在内网访问的平台不支持。启用 IP 白名单的平台可以用，见“IP 白名单支持”。

## 费用

主要是 AWS Continuum 代码漏洞扫描的费用：按受保护代码行数的月费，加按用量计的推理费，见[定价页](https://aws.amazon.com/continuum/pricing/)。另有少量 S3、CodeBuild、Secrets Manager、SNS、SQS、EventBridge、CloudWatch Logs 费用。用 `register-repo.sh --exclude` 把测试数据和第三方代码排除在扫描之外。

## 卸载

见 [`DEPLOY_zh.html`](DEPLOY_zh.html) 的“清理与卸载”：删除 Continuum 环境和集成，删除 stack，再清空并删除保留下来的 S3 桶。

## 开发

```bash
python3 -m unittest discover -s tests -v
uvx cfn-lint template.yaml   # uvx 随 uv 提供：https://docs.astral.sh/uv/
```

## 安全

参见 [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications)。

## 许可证

本项目基于 MIT-0 许可证，见 [LICENSE](LICENSE)。
