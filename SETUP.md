# 联网实验 · 从零到第一份草稿 PR

在自己的测试仓库做实验。下文的 `owner/workspace`、Issue 9、数字 ID、路径和 App 信息均为占位值，请统一替换。调度器目录与目标项目分开。

## 1. 准备 Windows 环境

使用 PowerShell 7、Python 3.10+（仅标准库）、Git、GitHub CLI 和已登录的 Codex CLI。检查 `python --version`、`git --version`、`gh auth status`、`codex --version`。确保 Git 已能通过 HTTPS 推送，gh 可建草稿 PR。若命令指向脚本包装器，请在配置填可直接启动的可执行文件路径。

目标仓库用 main 分支，提交一份不含私人信息的 AGENTS.md，开一个测试 Issue，并检出到本机。示例仓库名仅用小写字母、数字、连字符。确保 docs/notes.md 尚不存在。让 ChatGPT 的 GitHub 连接能在该 Issue 发评论。无 Connector 时可先做 [网页 smoke 实验](GUIDE.md#评论格式)，无法模拟真实 Connector 身份。

## 2. 配置独立回执 Bot

在 GitHub 的 Settings → Developer settings → GitHub Apps 创建自己的 App。此程序轮询，无需 webhook。仓库权限给 Issues 读写，保留 Metadata 读取。仅可选 GitProbe 需要 Contents 读取。把 App 安装到同一所有者名下，选 Only select repositories 并仅选测试仓库。记下 App ID、Client ID、App URL 的 slug 和安装设置网址中的 installation ID，生成 PEM 私钥。

从调度器根目录执行，使用全新的 credentials 目录。

```powershell
$homeDir = "$env:LOCALAPPDATA/TaskIntake"
$cred = "$homeDir/credentials"
$cfg = "$homeDir/config.json"
$state = "$homeDir/state"
New-Item -ItemType Directory -Path $cred -ErrorAction Stop
Copy-Item config.example.json $cfg
gh api user --jq .id
```

在文件夹属性 → 安全 → 高级中，确保新凭证目录归当前用户所有，禁用继承，仅当前用户和 SYSTEM 有访问权，应用到子文件。将私钥存为该目录下的 private-key.pem，同目录新建 UTF-8 的 app.json，检查两个文件的所有者和权限。不要上传这两个文件。

```json
{
  "owner": "owner",
  "slug": "example-dispatch",
  "app_id": 12345,
  "client_id": "Iv1Example",
  "installation_id": 67890,
  "repositories": ["owner/workspace"]
}
```

编辑 `$cfg` 指向的文件。`github_app.credential_dir` 相对于配置文件，`expected_bot` 填实际 slug 加 `[bot]`。把 watches 中的 author_ids 换为发任务账号的数字 ID（上面的 gh 命令仅适用于同一账号），填写实际 repo、issue、project、root 和 snapshot。project 等于仓库短名，root 为本机绝对路径。只选可交给模型且可公开的文件。

```powershell
pwsh -NoProfile -File ./github_app.ps1 -Operation Verify -CredentialDir $cred
python -B intake.py --config $cfg --state-dir $state once
python -B intake.py --config $cfg --state-dir $state status
```

核对 Verify 返回的 Bot 与完整仓库列表。首次成功轮询建立历史基线，旧评论不会执行。验证失败先检查目录权限、App ID、安装范围和 slug。

## 3. 开启一次交付

下面的命令会允许推送和建草稿 PR。只试本地提交时去掉 `--publish`，不发评论时去掉 `--post-receipts`。先确认 Git 作者信息适合公开。

```powershell
$repo = "owner/workspace"
$issue = 9
$root = "D:/projects/workspace"
git -C $root fetch origin main
$base = git -C $root rev-parse origin/main
$name = git -C $root config user.name
$email = git -C $root config user.email
python -B intake.py --config $cfg --state-dir $state grant-docs $repo $issue 30 --base $base --path docs/notes.md --author-name $name --author-email $email --runs 1 --publish
python -B intake.py --config $cfg --state-dir $state start-background --minutes 30 --run-docs --post-receipts
```

看到日志 poll_ok 后，与 ChatGPT 确认任务，让它通过 Connector 在对应 Issue 新发下面整块内容。只发块内四行，不加说明。

````text
<!-- ai-workspace-task:v2 -->
```json
{"event":"request","repo":"owner/workspace","issue":9,"executor":"codex","task":"draft-note","project":"workspace","action":"docs","path":"docs/notes.md","request":"根据项目规则给新成员写三条上手建议，只用标题、段落和列表。"}
```
````

## 4. 核对并停机

```powershell
python -B intake.py --config $cfg --state-dir $state status
gh pr list --repo $repo --state open --json number,isDraft,headRefOid,url
python -B intake.py --config $cfg --state-dir $state stop
python -B intake.py --config $cfg --state-dir $state revoke-docs $repo $issue
```

检查任务 completed、额度为零、两条回执来自同一 Bot，PR 为草稿且只新增指定文件。确认进程退出后用相同状态目录再运行 once，检查没有重复任务。可用 GitHub 请求与最终回执的 created_at 计算耗时。

未接取时核对基线和授权是否早于新评论、作者和 App 元数据是否匹配、任务名是否复用。任务名限 1–64 位小写英文、数字或连字符，以字母或数字开头。评论上限 4096 字符，字段严格匹配。更新、取消保留相同任务名和完整字段，改 event 为 update 或 cancel 后另发评论。发布状态不明时先查远端分支和 PR，避免重复发布。
