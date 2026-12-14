<div align="center">

# humanrizeai

**一份适用于 Codex、Claude Code 和 Antigravity 的长文降 AI 技能**

[![下载通用包](https://img.shields.io/badge/下载-humanrizeai.zip-087F5B?style=flat-square)](https://github.com/Winston798/humanrizeai/releases/latest/download/humanrizeai.zip)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](scripts/humanize_batch.py)
[![MCP](https://img.shields.io/badge/HumanizeAI-MCP-4F46E5?style=flat-square)](https://mcp2.humanizeai.pro/terms)
[![Agent Skills](https://img.shields.io/badge/Agent_Skills-SKILL.md-334155?style=flat-square)](SKILL.md)

[下载最新版](https://github.com/Winston798/humanrizeai/releases/latest/download/humanrizeai.zip) · [安装](#安装) · [使用示例](#使用示例) · [审查与修正](references/review-and-repair.md) · [版本记录](https://github.com/Winston798/humanrizeai/releases)

</div>

humanrizeai 把长文按段落分批，通过 HumanizeAI 的 `humanize_text` 工具改写。智能体逐批对照原文判断含义和语言质量，通过即停止，最多比较三版。最终按原顺序合并，复核全文，另存修正稿。

**运行环境**只需 Python 3.10 及以上版本、可执行本地命令的客户端，以及到 HumanizeAI MCP 服务的网络连接。脚本用 Python 标准库直连，无需安装浏览器、Node.js 或额外的 Python 包，也无需在客户端注册 MCP 服务器。

## 安装

三个客户端使用**同一个 [humanrizeai.zip](https://github.com/Winston798/humanrizeai/releases/latest/download/humanrizeai.zip)**。解压后，将其中的 `humanrizeai` 文件夹复制到所用客户端的技能目录。使用多个客户端时可以分别复制，各自独立更新。

| 客户端 | 安装后应能找到的文件 | 调用方式 |
| --- | --- | --- |
| [Codex](https://developers.openai.com/codex/skills/) | `~/.agents/skills/humanrizeai/SKILL.md` | `$humanrizeai` |
| [Claude Code](https://code.claude.com/docs/en/skills) | `~/.claude/skills/humanrizeai/SKILL.md` | `/humanrizeai` |
| [Antigravity](https://antigravity.google/docs/skills/) | `~/.gemini/config/skills/humanrizeai/SKILL.md` | 在 App 或 CLI 中输入 `/humanrizeai`，也可以直接说技能名 |

`~` 指用户主目录。Windows 下可在资源管理器地址栏输入 `%USERPROFILE%` 打开。确认没有多套一层同名文件夹，然后在客户端重新加载技能或新建会话。

已有 Codex 安装如果在 `~/.codex/skills/humanrizeai` 且能正常识别，直接在原位置更新即可，避免重复安装。升级前先保留本地修改和未完成任务。

<details>
<summary>用 Git 安装或更新</summary>

仓库根目录就是通用技能。首次安装时，在 PowerShell、bash 或 zsh 中只运行对应客户端的命令。

```sh
# Codex
git clone https://github.com/Winston798/humanrizeai.git "$HOME/.agents/skills/humanrizeai"

# Claude Code
git clone https://github.com/Winston798/humanrizeai.git "$HOME/.claude/skills/humanrizeai"

# Antigravity
git clone https://github.com/Winston798/humanrizeai.git "$HOME/.gemini/config/skills/humanrizeai"
```

通过 Git 安装后，在对应的 `humanrizeai` 目录中运行 `git pull --ff-only` 即可更新。通过 ZIP 安装的用户请下载新版并替换技能文件。

</details>

## 使用示例

在客户端附上你有权处理的文件，或直接提供正文。以下示例使用普通对话，三端都能读懂。

> 使用 humanrizeai 处理我上传的文章。保留原意、数字和专业术语，结束后给我全文，并说明有哪些必要修正。

> 使用 humanrizeai 处理 paper.tex 的引言。保留公式、引用键、标签和交叉引用，另存为新的 .tex 文件。请说明完成了哪些源码检查、是否实际编译。

> 使用 humanrizeai 继续 work/paper-01 里的任务。先检查进度，只补齐缺少的结果。

### 验证安装

在安装好的 `humanrizeai` 目录中运行以下命令。如果系统使用 `python3` 或 `py -3`，请相应替换 `python`。

```sh
python scripts/humanize_batch.py doctor
python scripts/humanize_batch.py doctor --online
```

第一条命令检查本地环境，`local_workflow_ready` 应为 `true`。第二条命令检查 MCP 握手和工具列表，成功后 `service_tested` 为 `true`。两条命令都不提交正文。

## 处理规则

| 阶段 | 行为 |
| --- | --- |
| 分批与调度 | 默认每批最多 200 个计数单位。英文按空白分隔，中日韩文字按字符保守计数。短段保持完整，超长段才拆分。默认最多 10 路并发，可用 `--workers` 调至 1–10 路。 |
| 逐轮审查 | A 级涵盖含义、事实、关键遗漏及引用损坏。B 级涵盖明确的语法、拼写、语气和可读性问题。只有 C 级差异或完全通过时，立即选用该版。 |
| 单词直修 | 如果唯一问题能通过一次明确的单词修改解决，记录原等级和改法，保留原始候选，在全文复核时落实修正。 |
| 三版择优 | 其他 A/B 级问题用同一批原文重新生成。第三版仍有问题时，对照三版选择需要修正最少且最忠实的候选，不拼接多版。 |
| 全文复核 | 合并后检查跨段逻辑、学术语气、事实和术语。只修复服务引入的明确 A/B 级问题。原文本身的疑点另行记录。 |
| 复读与导出 | 保留原文、各版候选、修正稿和修改记录。未决问题清零且完成最终复读后，导出新的 UTF-8 文件，保留原件。 |

例如，首轮处理 12 批，其中 9 批通过、1 批只需修正一个拼写、2 批存在实质问题。第二轮只提交最后这 2 批。

### 中断恢复

任务进度保存在工作目录。发生限流或连接异常时，脚本停止补入新请求，尽量收完在途结果。恢复时先校验本地回执，状态不明的请求不会自动重发。请保留整个任务目录，避免多个客户端同时写入同一任务。

完整操作见 [技能说明](SKILL.md) 和 [审查与修正规则](references/review-and-repair.md)。

## 文件与数据

- **正文会发往第三方服务。** `run` 将各批原文发送至 `https://mcp2.humanizeai.pro/mcp`。使用前请确认有权提交内容，并遵守 [HumanizeAI MCP 服务条款](https://mcp2.humanizeai.pro/terms) 和适用的学术规范。
- **本地记录包含原文和候选稿。** 任务目录应放在技能目录之外。公开反馈问题时，请使用脱敏样例。
- **文件格式有区别。** 纯文本和 LaTeX 源码可直接处理。完整工程和工具链可用时，智能体会对比编译结果。Word 和 PDF 需先提取正文，默认交付文本，不恢复原版式。
- **检测分数没有保证。** 语义审查由当前智能体完成。脚本记录版本、校验回执和审查结果，不测量 AI 检测分数。

## 开发与验证

仓库只维护一个 [SKILL.md](SKILL.md)、一套[批处理脚本](scripts/humanize_batch.py)和一份[审查协议](references/review-and-repair.md)。`agents/openai.yaml` 仅提供 Codex 界面信息。各端使用相同的执行流程。

在仓库根目录运行离线测试。测试使用合成文本和模拟的 MCP 响应，不会连接外部服务。

```sh
python -m unittest discover -s tests -v
```

从当前提交生成通用安装包。

```sh
git archive --format=zip --prefix=humanrizeai/ --output=humanrizeai.zip HEAD SKILL.md agents/openai.yaml references/review-and-repair.md scripts/humanize_batch.py
```
