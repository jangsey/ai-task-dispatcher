# 连续监听与开发返工

## 本机准备

按照 [SETUP.md](SETUP.md) 第 1、2 步完成 GitHub App 验证和历史基线。开发身份需要 Git、已登录的 gh、Codex CLI 和可用的项目工具链。控制面板使用 Python 自带的 Tk。下面以本仓库作为测试项目，目标检出的 origin 必须指向已配置仓库。

在仓库外的 config.json 中，将对应 watches 条目设为下例，替换实际仓库、账号 ID、检出路径、Issue 和测试命令。每个项目独立配置。development_base 是草稿 PR 的目标分支，checks 是在检出根目录执行的本机测试命令及参数。只在信任项目代码、测试和指定账号的情况下开启。模板默认不开启自动开发。

```json
{
  "repo": "owner/ai-task-dispatcher",
  "issue": 9,
  "author_ids": [12345],
  "allow_connector": true,
  "project": "ai-task-dispatcher",
  "root": "D:/projects/ai-task-dispatcher",
  "snapshot": ["AGENTS.md"],
  "development_base": "main",
  "checks": ["python", "-B", "-m", "unittest", "discover", "-v"]
}
```

snapshot 供旧版只读审阅使用。通用开发可读写独立项目检出，执行测试，并以当前开发身份提交、推送和建草稿 PR。外层测试在本机运行，和普通开发测试一样可能产生副作用。不要让不受信任的代码进入这个流程。敏感文件和常见密钥检查不能保证识别所有敏感信息。

## 启停

```powershell
$cfg = "$env:LOCALAPPDATA/TaskIntake/config.json"
$state = "$env:LOCALAPPDATA/TaskIntake/state"
python -B panel.py --config $cfg --state-dir $state
```

点击「开启监听」。窗口显示进程、最近轮询结果、当前任务和日志。关窗口后继续监听，点击「停止监听」才会请求停止。暂停派发仍可收件。也可以在同一目录使用以下命令。

```powershell
python -B intake.py --config $cfg --state-dir $state start-background --execute --post-receipts
python -B intake.py --config $cfg --state-dir $state status
```

停机用 `python -B intake.py --config $cfg --state-dir $state stop`。确认 running 为 false 后可再次启动。监听无默认截止时间，无开机自启或崩溃自拉起。停机不会强杀在途命令，已发出的网络请求可能完成。运行中断后，重启保留记录，不重放未确认的推送。

## 发起任务

向 ChatGPT 说明目标并确认，让它通过 GitHub Connector 在指定 Issue 新增一条独立评论。示例为一整行。

```text
/develop worker-stop-test 补充后台停止后释放队列锁的测试，运行相关测试并说明结果。
```

首词后是唯一任务名，最多 64 位小写字母、数字或连字符，以字母或数字开头。兼容 [v2 协议](GUIDE.md)，使用 handoff 且 request 以 `/develop ` 开头。普通聊天、网页 Issue 评论、Bot、历史评论和重复任务名不会自动开发。Issue 同时核对已配置账号和 Connector App。修改原评论不会开启新一轮任务。

## 审查和返工

在本机生成的开放草稿 PR 上，通过提交 Review 的正文发送如下指令，将占位符替换为当前 PR 的 40 位小写提交 SHA。普通评论、逐行建议或仅点击 Request changes 不会启动返工。

```text
/rework FULL_HEAD_SHA 请补测传入 0 和负数时启动失败，并确认没有启动子进程。
```

使用 COMMENT 或 REQUEST_CHANGES。GitHub 的 Review 返回值可能缺少来源 App，因此该入口信任已配置的 GitHub 用户账号，无法区分该账号下的 ChatGPT 和本人。若返回 App 信息则核对 Connector。监听器核对原任务、仓库、基准分支、草稿分支和当前提交，选取当前提交最新一条匹配的 Review。返工沿用工作区及会话，重新测试并推送。旧 SHA 的意见不会在新提交上自动重放。每轮需要新的明确意见，不自动合并。

## 排错与证据

- 开发使用 `codex exec --sandbox workspace-write --json`，返工用 `exec resume`。项目规则、技能与可用 MCP 沿用 CLI 环境。没有接入桌面聊天窗口。需要交互审批、目录信任或 MCP 不可用时，不能假设后台具备桌面能力。
- 任务串行执行，开发中另行轮询 Issue。失败退避，单次 Codex 最长 2 小时、本机测试最长 30 分钟。这两个上限只针对子进程。额度耗尽后查看状态并恢复派发。
- status 的 deliveries 提供分支、候选、已确认提交和草稿链接。本地状态目录中 development 下保留检出、模型和测试日志，可能含项目内容，请勿提交。receipt_unknown 表示发送结果未确认，先回读 GitHub。blocked、interrupted、publication_unknown 或 partially_published 需先检查本地及远端，再决定如何继续。
- 来源核对、任务执行与 GitHub 回执分别使用独立接口。GitHub App 负责 Issue 读写，gh 负责 PR 查询、审查读取和开发发布。不会更改 App 安装范围。
