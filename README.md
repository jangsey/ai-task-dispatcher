# AI Task Dispatcher · ChatGPT × GitHub × Codex

用一条 GitHub Issue 评论把讨论交给本机 Codex，拿回可审查的草稿 PR。**V0.4.1 公开示例**面向 Windows，保留原型的执行边界。一次实测从评论发出到结果回执用了 [52 秒](VERIFY.md)。

## 先在本机跑一遍

准备 Python 3.10+ 和 Git。以下测试用临时仓库做真实 Git 操作，用测试替身模拟外部服务。无需账号或密钥。

```powershell
git clone https://github.com/sygyzy-wdnmd/ai-task-dispatcher.git
cd ai-task-dispatcher
python -B -m unittest discover -v
python -B intake.py --help
```

预期看到 49 项测试通过和命令列表。想看完整流程，先读 [自动交付测试](test_auto_docs.py)，再按 [联网复现实验](SETUP.md) 操作。[命令与评论协议](GUIDE.md) 供查阅，[AI 接手说明](AGENTS.md) 可直接给同学的助手。

## 谁在什么时候工作

1. 用户和 ChatGPT 讨论目标、允许改动的范围与验收方式。用户确认后，ChatGPT 通过 GitHub Connector 在指定 Issue 发布结构化请求。聊天上下文不会自动传给下一位执行者。
2. 本机操作者预先配置项目并手动启动 Python 监听器。它轮询评论，核对真实来源和本地授权，用 SQLite 记录队列与版本。符合已有文档授权的新请求无需逐条点击。
3. 独立 Bot 在 Issue 报告开始。Codex CLI 基于指定提交的文本写出草稿，Python 检查内容，在独立检出中提交，用原有 Git 和 gh 开发身份推送并建草稿 PR。Bot 再报告结果。双身份用来区分工作消息作者，开发沿用正常授权。
4. 同学或其他 AI 打开同一 Issue 和 PR，按提交 SHA 查看差异、测试和限制。审查者把具体问题、复现方法和预期结果写回同一讨论，执行者按确认范围修改，再交审查。当前这一步需要人工协调。DeepSeek 等可参与阅读和交接，尚未接入本地执行器。

| 想完成的事 | 当前入口 | 实际能力 |
|---|---|---|
| 检查链路 | v1 smoke | 按评论指纹批准后返回固定标记 |
| 概括项目材料 | v2 review | 只读审阅清单，报告保存在本机 |
| 修改代码或现有文件 | v2 handoff | 交互式 Codex、人工检查和指定提交发布 |
| 自动交付 | v2 docs | 限时限次、基准固定、只新增一份指定 Markdown |

## 源码地图

`intake.py` 解析命令并调度，`listener_process.py` 管理 Windows 后台进程。`dispatcher.py` 校验评论、维护 SQLite 状态与去重。`adapters.py` 调用 Codex 和 `github_app.ps1`，后者负责 GitHub App 认证与评论。`auto_docs.py` 管理授权、快照及文稿检查，`development.py` 负责独立检出、差异检查和草稿发布。

## 下一阶段要解决什么

目标是手动开关、开启后持续运行、不随系统启动，复用正常 Codex 开发能力处理各类任务。前台 `watch` 已可持续轮询，后台当前最长 120 分钟，执行授权另有时限。后续应统一开发入口，避免每种文件各写一套执行器。

目标闭环为审查 PR → 绑定被审提交与反馈 → 在同一分支返工 → 重新测试 → 再审或停止。当前只监听配置的 Issue，尚无自动消费 PR 审查、连续返工、自动合并或注入桌面会话的能力。
