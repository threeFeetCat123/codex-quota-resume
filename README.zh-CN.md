# Codex Quota Resume

**Codex 跑到一半用完 5 小时或周额度？等额度恢复后，在原会话接着做。**

[English](README.md) · [Agent 接入](AGENTS.md) · [安全说明与扫描记录](SECURITY.md) · [MIT 许可](LICENSE)

## 直接把这段话发给你的 Agent

```text
帮我在本机安装 https://github.com/threeFeetCat123/codex-quota-resume
先检查源码，按 AGENTS.md 跑离线测试和安装预演。
用默认 auto 模式，兼顾 5 小时和周额度。钩子由我本人审核。
我确认后，检查状态是否为 READY，不要提交真实模型任务。
```

想先试试看，可以只让 Agent 跑 `manage.py demo --json`。不需要登录，不修改 Codex 配置。

按提示在 Codex 终端输入 `/hooks`，核对并信任指向 `.codex-quota-resume/auto_resume.py event` 的那一条 `PostModelRequest`。看到 `READY` 后，照常新建任务即可。已有会话不会被接管。

## 它什么时候会续跑

| 原会话发生了什么 | 工具怎么处理 |
| --- | --- |
| 5 小时额度用完，周额度还有 | 等 5 小时窗口刷新，再查一次 |
| 只用完了周额度 | 等周额度刷新 |
| 两个窗口都满 | 以较晚的刷新时间为准 |
| 正常完成、手动停止、会话已归档 | 不追加消息 |
| 等待期间你发了新消息、暂停或修改了目标、队列已有消息 | 跳过本次续跑 |
| 登录失效、其他报错、无法确认额度窗口 | 不凭报错文字猜测，不重复发送 |

工具要同时看到原轮次 `failed`、错误码 `usageLimitExceeded` 和对应额度已用 100%。如果账户只报告周额度，默认模式也适用。额度恢复后，工具会在原会话里追加一条可见的继续指令，要求先检查已完成的操作。它不会自动授权、切换账号或改变额度。

## 自己安装

适用于 Windows 和 Linux，依赖 Python 3.10+、已通过 ChatGPT 登录的官方 Codex CLI 和本机共享服务。以 Codex 0.179.0 的协议为目标，部分队列接口仍是实验性的。无需安装第三方 Python 包。Linux 上可将 `python` 换成 `python3`。

```sh
git clone https://github.com/threeFeetCat123/codex-quota-resume.git
cd codex-quota-resume
python -I -B -S -X utf8 manage.py demo
python -I -B -S -X utf8 manage.py check
python -I -B -S -X utf8 manage.py install --dry-run
python -I -B -S -X utf8 manage.py install
```

如只需周额度，用 `install --mode weekly` 替换最后一步，预演时也加相同参数。安装器只给当前用户注册一个钩子，保留其他钩子。收到 `NEEDS_TRUST` 时完成上面的人工审核，再执行验收命令。

```sh
python -I -B -S -X utf8 manage.py status
```

在远程项目上使用时，把它装在实际运行 Codex 的主机上。多台机器各自处理本机任务。请勿同步登录信息或工具状态。

## 管理和卸载

下面的命令分别用于取消一条尚未提交的等待、卸载当前机器的自动续跑。把 `THREAD_ID` 换成 `status` 返回的线程 ID。

```sh
python -I -B -S -X utf8 manage.py cancel THREAD_ID
python -I -B -S -X utf8 manage.py uninstall
```

- `waiting` 表示已登记等待，`queued` 表示 Codex 已接收继续消息。请到原会话查看实际进展。若显示 `sending`、`queued_check` 或 `review`，先核对队列，避免重复执行。
- 保留安装时的源码和 Python 环境，卸载和换版本时会用到。卸载不会撤销已发送的消息。没有自动更新、开机服务或额外监听端口。
- 需要机器和等待进程持续运行。重启、注销清理进程、客户端在发出失败事件前就拦截请求，都可能无法自动恢复。
- 每条保留记录最多尝试续跑 8 次。额度恢复会消耗正常用量或余额。外部操作有重复执行风险，建议让长任务自行保存检查点。
- 私有目录 `~/.codex-quota-resume/auto/` 保存账户指纹、线程和轮次标识、等待状态等。自动模式不另存任务正文。另有[手动单任务模式](MANUAL.md)，存储方式不同。
- 在 Windows 隔离测试中，Codex 0.179.0 记录了模拟额度错误，接收继续消息后在同一会话中完成了下一轮。尚未在真实账户上完成跨额度周期的端到端验证。
- 2026 年 12 月 19 日，Microsoft Defender 扫描了[清单](SHA256SUMS)中的 6 个 Python 文件，未发现威胁。项目尚未接受独立安全审计。详见[扫描记录和复查步骤](SECURITY.md#scan-record)。

独立开源项目，与 OpenAI 无隶属或背书关系，按 [MIT 许可证](LICENSE) 提供，不附带担保。

如果它让你少守了一次刷新时间，欢迎点个 Star。
