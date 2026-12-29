# H5 后退缓存恢复与未保存输入保护三轮审计

## 第一轮 · 隐私与权限保护

- 原有 `pageshow`（`persisted`）处理是立即整页刷新，虽然安全，但会话和项目未变时也会丢失内存中尚未保存的字幕和目标输入。现改为进入后退缓存（`pagehide` 且 `persisted`）时**同步**在 `<html>` 上设置 `data-cutflow-resume` 属性，浏览器缓存 DOM 快照时工作区已被 CSS 隐藏，只露出恢复核验卡片。
- 从缓存恢复（`pageshow` 且 `persisted`）时立即保持遮挡，先用 `cache: 'no-store'` 调用 `/api/local/session` 核对当前账号；只有返回账号与页面记录的 `sessionIdentity` 一致，才继续核验当前打开项目的 `/availability` 接口。
- 账号在其他页面或外部工具中切换时，`checkSession` 或 `apiFetch` 发现身份不一致/会话变更头，会沿用 `reloadAfterExternalSessionChange` 的既有清理与重载流程，不展示前一账号的未保存内容。测试同时禁用了 `BroadcastChannel` 与存储事件以强制覆盖“带外 Cookie 切换”路径。
- 核验完成前遮挡持续生效，定时项目可用性检查和页面重新可见触发的常规检查在存在 `data-cutflow-resume` 时不会执行；核验成功后焦点移到当前字幕输入框（无字幕输入框时回到主题输入框）。恢复核验层不写入 `localStorage`、`sessionStorage` 或 Cookie，未保存字幕与目标只保留在页面内存中。

## 第二轮 · 一致性与异常恢复

- 会话核验失败（断网、超时或服务异常）时继续遮挡工作区，显示错误提示，并在解除 `resumeChecking` 后通过 Vue ref 将焦点移到可用的“重试核验”按钮。按钮原先在 `catch` 内仍处于 `disabled` 状态会导致浏览器拒绝聚焦，现已修正顺序并加入焦点断言；核验中按钮显示“正在核验…”。
- 项目可用性检查返回 404 时才视为已删除或已到期，调用既有的 `forgetDeletedProject` 清除已撤销内容；网络失败、超时或非 404 错误不会当作项目删除。项目已删除后的界面只保留脱敏状态说明，原未保存字幕不再出现。
- 核验过程使用 `resumeEpoch` 计数与页面引用双重校验：较早一次恢复请求的迟到响应、重复 `pagehide` 或重新进入缓存都不能解除新的遮挡。测试用延迟释放 `/availability` 响应验证了“旧恢复结果不能揭开后续隐藏”。
- 遮挡前 `sessionStorage` 中已有的项目请求恢复线索在离线失败、重试和成功恢复全过程中保持不变；正常项目请求持久化屏障（上一批 `f963e21`）与结果未知核对逻辑不回退。
- 未在恢复时把当前输入正文持久化到磁盘。浏览器进程被杀死、操作系统回收标签页、内存被释放或缓存项被驱逐时，未保存输入仍会丢失，页面仍按原有的未保存提示规则处理。

## 第三轮 · 验证证据与环境边界

- `apps/h5` 运行 `npm run build`（`vue-tsc --noEmit` + Vite 生产构建）通过。
- 新增 `python tests/e2e/h5_bfcache_resume_smoke.py` 通过，覆盖 `same_account`、`session_offline_retry`、`project_offline_retry`、`stale_response`、`project_deleted`、`account_switch` 和新增的 `focus_and_clue_preservation`（失败后焦点在重试按钮、重试成功后焦点回到字幕框、缓存前恢复线索在断网重试后仍完整保留）。
- 回归验证：`h5_project_request_recovery_smoke.py`、`h5_deep_link_smoke.py`、`h5_session_isolation_smoke.py` 和 `h5_upload_resume_smoke.py` 四组浏览器测试均通过。
- **真实缓存命中说明**：测试脚本附带用另一页面执行 `goto` 后退导航探测真实浏览器 bfcache。在本机 Vite 开发服务器下，通过 CDP `Page.backForwardCacheNotUsed` 捕获到 Chromium 拒绝恢复的原因包括 `BrowsingInstanceNotSwapped`、`BackForwardCacheDisabled`（详情指向 Vite 客户端 `/@vite/client` 的 WebSocket）以及 `BackForwardCacheDisabledByCommandLine`（Playwright 默认禁用 BFCache 的启动参数）。因此专项脚本在本环境的输出 `actualCacheHit` 为 `false`，用例主要通过派发 `PageTransitionEvent('pagehide'/'pageshow', { persisted: true })` 合成事件验证状态机。独立对照脚本在去除 `--disable-back-forward-cache` 并跨 `.test` 域名导航的纯静态页面上确认能得到真实的 `hide:true` 和 `show:true`（即使保留 `beforeunload` 监听器、桌面 Chrome 也不弹离开确认框），但未将该结果算作 H5 页面的真实缓存实测通过。
- Windows 下测试脚本退出清理临时目录时，曾因 `api.log` 句柄尚未完全释放出现一次 `PermissionError [WinError 32]`（所有浏览器断言与 `browser.close()` 均已完成）；单独复跑专项后正常退出并输出 `ok: true`。这与既有 `h5_session_isolation_smoke.py` 出现的 Windows 进程句柄释放时序一致，属于测试进程清理问题而非产品断言失败。
- 尚未在 iOS Safari、Android Chrome 或带真实操作系统屏幕快照的移动设备上验收。移动浏览器的快照预览、回退手势和缓存驱逐策略可能与桌面合成事件不同；实际发布前仍需真机矩阵验证。
- 完整 Python 回归：`.venv/Scripts/python.exe -m unittest discover -s tests` 共 **506 项通过**（338.099s）；日志中的清理失败/回执 ERROR 来自故障注入用例，最终结果为 `OK`。
