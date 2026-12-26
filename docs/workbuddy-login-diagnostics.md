# WorkBuddy 浏览器登录诊断

管理端 WorkBuddy 文件导入会按文件记录 `FILE_IMPORT`。成功时为 `SAVED`，附 `INSERTED` 或 `UPDATED`。已过期、比库内登录旧、解析失败分别为 `SKIPPED_EXPIRED`、`SKIPPED_OLDER`、`SKIPPED_INVALID`。文件导入与浏览器登录是独立操作，各有自己的随机 ID。不会记录文件路径或账号信息。

浏览器扫码成功后，面板通过轮询自动保存凭据。收起弹窗会继续轮询，取消登录或关闭管理页面会停止后续轮询。等待面板提示「登录态已更新」或「账号已添加」即可，无需再点文件导入。

管理端 WorkBuddy `POST /admin/workbuddy/login/start`、`GET /admin/workbuddy/login/poll`，以及它们调用的上游 state/token/account 和本地账号 upsert。服务 lifespan 启动时将 `STARTUP/READY` 投递给同一写入器，不发起登录，也不访问上游。先通过无网络隔离测试，再到真实服务复现；复现前确认新启动的 `STARTUP/READY` 已落盘（这只验证诊断写入，不代表上游可用）。

## 路径与保留

| 平台 | 当前文件 |
| --- | --- |
| Windows | `%LOCALAPPDATA%\Buddy2api\workbuddy-login-diagnostics\workbuddy-login.jsonl` |
| Linux | `~/.local/state/Buddy2api/workbuddy-login-diagnostics/workbuddy-login.jsonl` |
| macOS (Darwin) | 不落盘：无法核验目录和文件的扩展 ACL，权限位不足以确认安全 |

启动和登录只向每进程 128 条的队列做非阻塞投递，由一个后台 daemon 按入队顺序处理所有文件 I/O。队列满时丢弃新事件；目录或文件不安全、锁竞争、存储错误也可能丢事件。进程退出不等待写完，以上情况均不改变登录行为。Windows 以规范化后的固定日志路径的摘要区分跨会话互斥体，避免不同用户的日志共用一个受 DACL 保护的锁。

每行是一个 JSON 对象，最多 512 字节。当前文件上限为 256 KiB，轮转只保留上一份 `workbuddy-login.jsonl.1`（总上限 512 KiB），没有按天保留的保证。若写入中断，下次写入在锁内最多读取末尾 512 字节，将可定位的残行截到上一换行符（不足 512 字节且没有换行符则截为空）；找不到边界时不改动文件并丢弃本次事件。

Windows 会锁定逐级目录句柄，拒绝重解析点并检查所有者。在系统用户配置目录存在额外的修改权限时，默认路径以受保护的 Buddy2api 目录作为私有边界，继续检查日志目录和文件的独立权限，不修改现有系统权限。

## 访问日志边界

`python server.py` 显式设置 `access_log=False`，关闭所有 Uvicorn 访问日志。`uvicorn server:app` 不使用这个设置；应用导入时安装的过滤器只检查标准 `uvicorn.access` 记录的路径部分，丢弃包含完整登录路径段的条目（含任意 `root_path` 前缀、`/` 子路径及进入应用前的协议层拒绝），不检查查询字符串。为保护登录信息，这也可能过滤路径中偶然包含完整登录路径段的其他标准访问记录；其他路径的访问日志不会被关闭。

反向代理、其他 ASGI 日志格式及自定义中间件的日志不受此过滤器控制，应关闭相应访问日志或确保不记录登录查询字符串。无论使用程序入口、Uvicorn CLI flags 或自定义部署，**不要启用 Uvicorn TRACE 日志或 Starlette debug**：它们可能记录请求、响应或异常等敏感内容；本过滤器不保护这些日志。

## 怎么读

- `trace_id` 是随机 UUID，不由 OAuth `state` 计算。复现时使用单 worker：OAuth 会话只在进程内，同一 worker 的 start、后续 poll 和缓存结果才会复用同一会话 ID。无会话的 poll 和路由前置拒绝各自有独立 ID；诊断不延长已有 600 秒会话 TTL。
- `START` / `POLL` 每个请求最多一条摘要，`http_status` 是管理路由的状态；上游阶段的 `http_status` 是上游自己的状态。例：上游 token 返回 503 时，poll 仍按原行为返回 200、`done: false`。取消不会补造一个 HTTP 状态。
- `business_code` 只在上游明确返回整数 `0` 或字符串 `"0"` 时记录为 `0`；缺省值、布尔值和其他值都不写。用固定 `result` 区分 HTTP 错误、网络错误、无效响应、业务拒绝、缺 access、UID 拒绝等。`UPSERT` 成功时只记录 `INSERTED` 或 `UPDATED`，不记录账号编号。
- 文件不记录 state、请求或响应内容、URL、凭据、UID、账号信息或异常文本。前置拒绝仅记录固定 `REQUEST_REJECTED` 和状态码，不记录拒绝详情。本诊断不覆盖其他管理接口、聊天流量或浏览器侧行为。
