# AI Task Dispatcher

把 ChatGPT 中确认的需求交给本机 Codex，回到 GitHub 审查变更。这个 Windows / Python 项目用 Issue 评论传递任务，用 SQLite 记录处理进度，用草稿 PR 留下可复查的结果。

**[一次 52 秒的交付记录](VERIFY.md)** · [离线试跑](#离线试跑) · [联网部署](SETUP.md) · [命令与评论格式](GUIDE.md) · [AI 协作说明](AGENTS.md)

![任务流程示意。GitHub 接收请求，本机检查授权，Codex 生成文稿，提交草稿 PR 后由人审查。](docs/workflow.svg)

## 一个可核对的案例

一次文档任务开始前，操作者只授权 30 分钟内新增一份指定的 Markdown 文件，限一次。ChatGPT 通过 GitHub Connector 发送请求。本机领取任务后，在独立分支生成文稿、检查差异并创建草稿 PR。审查者决定是否采用。

| GitHub 时间（UTC） | 实际事件 |
| --- | --- |
| 10:19:23 | Issue 收到请求 |
| 10:19:38 | 独立 Bot 报告开始执行 |
| 10:20:15 | Bot 返回结果，草稿 PR 已生成 |

**52 秒**是 v0.4 原型这一次请求到结果回执的间隔，包含轮询等待，不含人工审查与合并。重启复用原状态库后，两轮轮询未重复执行。[查看原始时间线与验收范围](VERIFY.md)

## 哪些工作交给自动化

当前公开版本为 **v0.4.1**。只有预先授权的单文件文档任务可以自动交付，通用代码修改保留人工检查。

| 场景 | 入口 | 结果与边界 |
| --- | --- | --- |
| 检查连接 | `v1 smoke` | 核对评论指纹，批准后返回固定标记 |
| 只读审阅 | `v2 review` | 按清单读取项目材料，报告留在本机 |
| 新增指定文档 | `v2 docs` | 固定基准版本、路径、时限和次数，产出草稿 PR |
| 修改代码或已有文件 | `v2 handoff` | 交互式 Codex 工作，人工检查后按指定提交发布 |

设计时重点处理了三种容易出错的情况。

- **同一条评论被反复读到。** [dispatcher.py](dispatcher.py) 在 SQLite 中保留任务与评论版本。恢复时复用状态库，可追踪哪些任务已经处理。
- **请求超出授权。** [auto_docs.py](auto_docs.py) 将授权与仓库、目标路径及基准快照关联。[development.py](development.py) 在独立检出中核对变更范围。评论正文不能自行扩大权限。
- **执行者与结果回执混淆。** [adapters.py](adapters.py) 和 [GitHub App 脚本](github_app.ps1) 负责对接。独立 Bot 只报告工作状态，开发操作沿用获授权的 Git 和 gh 身份。Bot 认证失败时不改用个人账号发回执。

## 离线试跑

准备 Python 3.10+ 与 Git。克隆后，测试无需模型密钥、GitHub 凭据或联网服务。

```powershell
git clone https://github.com/sygyzy-wdnmd/ai-task-dispatcher.git
cd ai-task-dispatcher
python -B -m unittest discover -v
python -B intake.py --help
```

预期通过 **49 项离线测试**，并列出可用命令。测试在临时目录中执行真实 Git 操作，模型调用和远程发布使用模拟。可从 [文档任务测试](test_auto_docs.py)、[开发交付测试](test_development.py) 和 [调度测试](test_dispatcher.py) 查看失败路径。

## 在自己的项目里试用

1. 先按 [联网实验](SETUP.md) 准备独立测试仓库、测试 Issue 和 GitHub App。把 [示例配置](config.example.json) 复制到仓库外，替换占位值。私钥、状态库和本机报告不要提交。
2. 按 [操作指南](GUIDE.md) 在本机启动监听，先做 smoke 测试。只轮询已配置的 Issue。前台 `watch` 可以持续运行，当前后台最长运行 120 分钟，任务授权单独计时。
3. 用 [协议模板](GUIDE.md) 写清目标、允许修改的内容和验收方式。聊天上下文不会自动传给执行端。完成后核对分支、提交、差异和测试，再人工决定下一步。

入口见 [intake.py](intake.py)，后台进程管理见 [listener_process.py](listener_process.py)。当前主分支不自动消费 PR 审查意见、不连续返工、不自动合并。公开版以离线复测为准，联网案例使用早期原型。
