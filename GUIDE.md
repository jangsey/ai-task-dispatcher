# GitHub 任务接取器

本文介绍兼容的 V0.1–V0.4 流程。V0.5 通用开发、返工和面板见 [连续监听指南](CONTINUOUS.md)。默认只扫描已指定的 Issue。实质执行须显式启用，并满足评论版本审批或限时只读审阅授权。

## 环境和身份

- Windows、已有 PowerShell 7、Python 3.10+ 和已登录的 Codex CLI。Python 只使用标准库。
- 将 [config.example.json](config.example.json) 复制到 Git 仓库外，填写本机 `codex`、`github_app.pwsh` 和 `github_app.credential_dir`。若命令不在 PATH，用实际可执行文件路径。示例只观察合成 Issue #9，新增观察对象须指定仓库、Issue 和审核过的数字账号 ID。
- 实行双身份：Issue 接取、回复和协作回执用 `example-dispatch[bot]`，开发操作如分支、推送、PR 和常规 Git/MCP 仍可用原获授权的身份。Bot 认证或署名核验失败就报告，无个人账号回退。未来 DeepSeek 同样使用自己的 Bot 回执，保留原开发身份和权限。
- 工具默认调用随版本交付的 [GitHub App 脚本](github_app.ps1)。凭证目录中的 `app.json` 与 `private-key.pem` 只供当前 Windows 用户与 SYSTEM 访问。私钥、令牌、实际配置和状态库留在 Git 外。若旧配置显式指定了旧版 `auth_script`，移除该字段以读取新版来源元数据。
- 受保护的 `app.json` 中，`repositories` 是显式仓库白名单。部署或修改清单后，先用 `github_app.ps1 -Operation Verify -CredentialDir ABSOLUTE_CREDENTIAL_DIR` 核对完整安装范围。校验要求选定仓库的实际集合与白名单一致，运行时仍只向配置中的目标仓库申请单仓库权限。
- 每次操作在 PowerShell 进程中按需生成短期安装令牌。读取只申请单仓库 `issues:read`，回执才申请 `issues:write`，可选 Git 探针只申请 `contents:read`。令牌不写入文件或打印。Git 探针用于检查独立身份的只读可用性，不替换个人 Git 凭据。

## 运行

从本目录运行，配置和状态放 Git 外。以下路径是示例。

```powershell
$cfg = "$env:LOCALAPPDATA/TaskIntake/config.json"
$state = "$env:LOCALAPPDATA/TaskIntake/state"
python -B intake.py --config $cfg --state-dir $state once
python -B intake.py --config $cfg --state-dir $state status
```

1. `once` 扫描一轮，`watch` 在前台持续轮询，Ctrl+C 退出。首次成功读取时建立历史基线，旧评论及其后续编辑不会成为新候选。任何已配置 Issue 读取失败时停止本轮派发，前台模式会退避。
2. 查看 `status` 的来源链接、评论 ID、完整 SHA-256 指纹及状态。用户实际阅读后，通过同样的全局参数运行 `approve OWNER/REPO ISSUE TASK COMMENT_ID DIGEST`，批准必须和当前评论版本匹配。使用同一 GitHub 账号的 ChatGPT 与用户无法单靠作者 ID 区分。
3. `once --execute` 或 `watch --execute` 执行已批准的无害 `smoke`，每轮最多一项。只有再加 `--post-receipts` 才会发布成功回执，并校验实际账号。 未配置自动开发的 `handoff` 只进入人工交接状态，供用户在正常开发会话中处理。
4. `pause` 持久暂停，`resume` 恢复，`cancel OWNER/REPO ISSUE TASK` 撤销候选。已开始的 CLI 进程有超时边界，取消会抑制回执。另开终端调用 `stop` 可请求退出，前台也可按 Ctrl+C。重启将中断任务标为 `interrupted`，额度失败暂停队列。结果不明的回执不会自动重发。

## V0.2 自然语言审阅

在本机配置的单个 `watches` 条目增加以下字段。每个项目使用自己的仓库、Issue、用户数字 ID 和检出目录。将 `project` 设为仓库名，`root` 设为已核对的绝对检出路径，`snapshot` 只列经确认可交给 Codex 的文本。每个项目单独配置。

```json
{
  "repo": "owner/workspace",
  "issue": 9,
  "author_ids": [12345],
  "allow_connector": true,
  "project": "workspace",
  "root": "D:/projects/workspace",
  "snapshot": ["AGENTS.md"]
}
```

启用 `allow_connector` 后，要求 GitHub 返回 `User` 类型、配置的用户 ID，以及 App ID `1144995` 和 slug `chatgpt-codex-connector`。网页评论保留逐条审批。Bot、未知 App、正文自称身份及缺失的 App 元数据均不触发。首次扫描仍只建立基线。

V0.2 使用独立的结构化版本和自然语言请求。下面的代码块外部缩进仅供展示，GitHub 正文从标记开始。

    <!-- ai-workspace-task:v2 -->
    ```json
    {"event":"request","repo":"owner/workspace","issue":9,"executor":"codex","task":"review-routing","project":"workspace","action":"review","request":"根据提供的项目文档，概括不同项目的任务归属规则与交接要求。"}
    ```

- `review` 仅审阅本地清单里的显式文本，最多 12 个文件、合计 32 KiB。Codex 在临时目录中以只读模式运行，禁用 shell、网页搜索和子代理。报告在状态目录下的 `reports/<session_id>.md`，回执只发任务状态和来源链接。
- `handoff` 可登记涉及代码改动、命令、外部操作等开发需求。批准后进入人工交接，也可使用下方 V0.3 的开发命令。
- `grant-review OWNER/REPO ISSUE MINUTES` 为配置的 Connector 来源开通限时只读审阅，期限 1–1440 分钟，新评论仍须通过基线和来源校验。先用 `once` 建立基线，再授权和发评论。授权前已发布的评论继续等待逐条批准。用 `revoke-review OWNER/REPO ISSUE` 撤回未领取的自动审阅权限。
- `review` 读取选定路径当时的本机内容。V0.4.1 的持续授权绑定完整项目路由、检出位置、文件清单、作者和来源开关；旧版授权或路由变化后要重新授权。需要固定基准内容的自动文档任务使用下文的 `docs`。
- 前台使用 `watch --execute --post-receipts` 或运行相同参数的 `once`。启动扫描、领取执行和发回执分别受既有开关控制。

## V0.3 Windows 后台监听

以下示例沿用上文的 `$cfg` 和 `$state`。同一状态目录只能运行一个监听器。启动失败时查看命令返回的日志路径。启动成功表示子进程已获得队列锁，日志出现 `poll_ok` 后确认首次轮询成功。

V0.4.1 要求启动器确认后，子进程才开始轮询。超时会尝试终止并核实子进程是否已退出。若返回 `background_start_unconfirmed_no_ack`，启动器未确认子进程已退出，用 `status` 核对后再尝试启动。未获确认的子进程不会派发任务。

```powershell
python -B intake.py --config $cfg --state-dir $state start-background --minutes 30
python -B intake.py --config $cfg --state-dir $state status
python -B intake.py --config $cfg --state-dir $state stop
```

后台只由操作者显式启动，省略 --minutes 时持续运行，也可指定 1–120 分钟。默认扫描。使用 `--execute` 执行原有低风险任务，使用 `--post-receipts` 发送回执。使用 `pause` 或 `resume` 控制派发，使用 `stop` 请求退出。到期不再领取新任务。在途任务和网络调用仍受原有超时限制。SQLite 保留队列和日志状态，重启会记录中断并去重，日志位于状态目录。后台不会随系统启动或自动拉起。

## V0.3 开发交接与草稿 PR

使用已配置项目的全新 v2 `handoff` 评论。先确认 `status` 中所列来源链接、评论 ID 和指纹，再在本机查看实际请求。准备命令以显式的本机仓库、主分支基准 SHA 和允许改动的具体文件批准这一版本。每个 `--path` 是一个仓库相对文件路径，可重复指定。当前接受 `.md`、`.txt`、`.gd`、`.py`。

```powershell
python -B intake.py --config $cfg --state-dir $state dev-prepare OWNER/REPO ISSUE TASK COMMENT_ID DIGEST --base MAIN_SHA --path docs/notes.md
python -B intake.py --config $cfg --state-dir $state dev-open OWNER/REPO ISSUE TASK COMMENT_ID
python -B intake.py --config $cfg --state-dir $state dev-check OWNER/REPO ISSUE TASK COMMENT_ID
python -B intake.py --config $cfg --state-dir $state dev-publish OWNER/REPO ISSUE TASK COMMENT_ID --head REVIEWED_COMMIT_SHA
```

`dev-prepare` 在状态目录下建立独立检出和任务分支，原项目检出无需切换。 `dev-open` 在该检出启动正常的交互式 Codex CLI，使用工作区写入沙箱和现有审批配置。评论正文作为待处理的任务数据传入。修改、测试和本地提交按该会话原有权限完成。

发布前检查完整提交差异，确认没有敏感内容，然后通过 `dev-check` 核对实际改动和获准路径。路径检查覆盖历史提交，也会报告曾加入提交而后被删除的越界文件。 `dev-publish` 只接受明确指定的、干净且在范围内的提交，重新核对来源、远端 `main` 和分支。它使用已有 Git/gh 开发身份推送独立分支并创建草稿 PR，无强推或合并。重复调用可复用同一提交对应的草稿 PR。写回 Issue 仍使用独立 Bot 身份。

## V0.4 自动文档草稿

V0.4 支持自动新增一份获准 Markdown。使用与上文相同的项目路由和状态目录。先成功扫描建立基线，再在本机发放限时授权，核对远端主分支和审批范围。以下示例需替换基准 SHA、作者和文件路径。

```powershell
python -B intake.py --config $cfg --state-dir $state grant-docs OWNER/REPO ISSUE 30 --base MAIN_SHA --path docs/notes.md --author-name "Existing Git Author" --author-email AUTHOR_EMAIL --runs 1 --publish
python -B intake.py --config $cfg --state-dir $state start-background --minutes 30 --run-docs --post-receipts
```

授权精确绑定项目、Issue、Connector 来源、配置中的文本快照、主分支基准及新增路径，最长 120 分钟。单次授权可领取 1–5 个任务，失败也消耗额度。不加 `--publish` 时只生成本地提交。以 `revoke-docs OWNER/REPO ISSUE` 撤销，使用 `status` 查看授权、运行状态和产物，用 `stop` 退出。撤销、来源编辑、暂停或过期会阻止尚未开始的发布，已经发出的远端请求无法撤回。后台使用原有 Git/gh 和 Bot 权限，登录失效、平台审批或结果不明时保留证据，停止自动重试。

Connector 在监听就绪后发布全新 v2 请求。仓库、Issue、项目及 `path` 均须与授权相符，任务标识须为新值。以下为正文格式。

    <!-- ai-workspace-task:v2 -->
    ```json
    {"event":"request","repo":"owner/workspace","issue":9,"executor":"codex","task":"draft-note","project":"workspace","action":"docs","path":"docs/notes.md","request":"根据提供的协作规则，写一篇简短上手说明，只用标题、段落和列表。"}
    ```

Codex 在已有只读沙箱中生成文稿。V0.4.1 从授权基准提交提取选定的 UTF-8 常规文件，`status` 中的文档结果记录基准 SHA 和每个文件的 SHA-256。签发授权前只选择已核准可提交给 Codex 的文本。文稿检查会发现常见凭证格式、可疑结构和越界改动，但正则可能漏检改写的凭证、个人信息和机密正文。对这类资料应停止自动发布，转人工审阅。

每次推送和创建草稿 PR 前分别复核授权、取消、来源和监听状态。分支已确认推送而草稿尚未确认时记录 `partially_published`，请求已开始且结果不明时记录 `publication_unknown`。进程崩溃后保留最后已知阶段，需要先核对远端分支和草稿再决定是否继续。已发请求无法保证撤回，工具不会自动重发结果不明或部分发布的任务。

当前草稿限纯 Markdown 标题、段落及列表。需要执行命令、改代码、编辑现有文件或扩大工作范围的请求应交给 `handoff` 流程。后续方向见 [README](README.md)。

## 评论格式

评论必须是整个结构化块，仓库、Issue、作者和执行者均须匹配。以下缩进仅为文档展示，实际评论不需要前导空格。

    <!-- ai-workspace-task:v1 -->
    ```json
    {"event":"request","repo":"owner/workspace","issue":9,"executor":"codex","task":"first-smoke","action":"smoke"}
    ```

新的 `update` 评论让旧批准失效，编辑或删除原评论也会使批准失效。新的 `cancel` 评论取消未完成候选。普通评论、Bot、未知 App、重复、未授权来源和历史记录不触发任务。SQLite 保留元数据、指纹、授权、状态和事件。已获准的自然语言请求仅按数据传给 Codex。

## 验证与后续适配

- `smoke` 使用 Codex CLI 临时会话、只读沙箱和禁止审批升级，固定本地提示只要求返回指定标记。只有收到完成事件及标记才算成功。记录可用线程 ID；未接入现有桌面会话，也未启用真实项目无人值守编辑。
- `Reader`、`ReceiptWriter` 和 `Executor.run(action)` 分离。DeepSeek Harness 后续可复用队列、审批和回执规则，增设自己的执行及 Bot 适配器。当前未启用，也没有读写其凭证。
- 运行 `python -B -m unittest discover -v`。离线边界测试和本机观察结果见 [VERIFY.md](VERIFY.md)。GitHub 完整分页用于检查编辑及删除，目前每轮每个 Issue 最多 100 页，超限停止本轮。无需安装依赖、设置计划任务或开机启动。

参考：[Codex 非交互模式](https://learn.chatgpt.com/docs/non-interactive-mode) · [GitHub Issue 评论 API](https://docs.github.com/en/rest/issues/comments#list-issue-comments) · [GitHub App 安装令牌](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app)
