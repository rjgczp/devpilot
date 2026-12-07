# DevPilot 开发与验收

## 当前 MVP 验收目标

复用现有的隔离演示，不新建调度器或测试环境。目标是：浏览器以临时 Owner 登录，打开预置 Monitor，明确确认授权，Worker 只检查固定的隔离 fixture，历史页在不手动刷新的情况下显示真实结果。仓库的现有浏览器用例还会检查拒绝其他目标、三个 60 秒周期、状态与耗时。普通管理模式的 Monitor 不接这个执行器；生产外网探测保持关闭。

## 一套验收，本机和 CI 复用

在有 Docker、Linux 容器所需 IPv6/NET_ADMIN 能力、Node 24+、Python 3、OpenSSL、`make` 的开发机准备浏览器（首次需要下载依赖）：

```sh
npm ci --prefix web
(cd web && npx playwright install chromium)
make verify
```

Linux 缺少浏览器系统库时，在适当权限的开发环境安装 Playwright 系统依赖，或使用 GitHub Actions 的 `Isolated Web demo` 工作流。该工作流可手动触发，也保留原有触发入口；CI 调用同一个 `make verify`，不维护第二套启动和等待流程。

入口启动并清理本次独立演示，等待本次启动 PID 的临时凭据后运行测试，不借用另一场演示的凭据。模型调用保持 fixture mock，不继承真实模型配置。启动失败、超时或测试失败会以失败退出，输出本机日志与证据的路径。默认输出位于被 Git 忽略的 `.devpilot-isolated-demo/`。用 `./scripts/mvp.sh demo` 看交互式演示；参见[隔离边界](isolated-web-demo.md)和[本地 MVP 模式](mvp.md)。不要同时在同一机器上占用演示端口运行两场演示。

通过只代表这个固定 fixture 流程可重复，不代表可进行生产部署、可访问任意目标或已解决其他 OpenSpec 验收缺口。Go 单元测试、常规 Dashboard 测试及原有 CI 仍按各自范围使用。

## 不靠搬运聊天交接

1. 从当前分支、HEAD、PR 检查和相关 OpenSpec change 找到真相；历史报告里的状态只说明当时，不当作今天的结论。
2. 开做前写一句“本轮交付 X；Y 出现才算通过”；改完用本轮 HEAD 实测。环境不具备就记为未执行，并保留原因，不能以 mock、旧 SHA 的绿灯或脚本检查替代真实 browser/Worker 验收。
3. 把结论写进 PR 的 **Validation** 和 **Handoff**：实际验证过的 SHA、命令与结果、没测什么、下一步是谁拿到仓库就能做的动作。已存在的 OpenSpec tasks 仍是范围记录，不另建第二份长待办。不要把凭据或私人部署细节贴进公开 PR。
