# 部署与反向代理示例

本目录只提供本机/受控内网联调用的 HTTPS 反向代理示例，**不代表已具备公网部署条件**。认证实现仍有账号恢复、远程邀请码管理、完整审计、跨库原子一致性和更多生产加固缺口，详见 [认证实现状态](../docs/auth-implementation.md) 与 [后续完善清单](../docs/remaining-improvements.md)。

## 拓扑

- 反向代理终止 TLS，并将 `/api/` 转发到只监听 `127.0.0.1:8000` 的 API。
- H5 构建产物 `apps/h5/dist` 由同一来源提供，避免跨源 Cookie 和 CSRF 问题。
- 执行器单独运行，使用与 API 相同的项目、上传、任务和产物路径。
- API 环境变量建议：

```powershell
$env:CUTFLOW_COOKIE_SECURE = '1'
# 只填写实际直连 API 的代理地址/CIDR；不要信任任意客户端自带的 X-Forwarded-For
$env:CUTFLOW_TRUSTED_PROXIES = '127.0.0.1/32'
```

反向代理必须覆盖或追加受信转发链，不能把客户端自带的 `X-Forwarded-For` 原样透传给 API。API 仅在直连对端位于 `CUTFLOW_TRUSTED_PROXIES` 时解析该头，并自右向左跳过受信代理取首个非受信地址。

代理还须保留 H5 发出的 `X-Cutflow-Expected-Account` 请求头和 API 返回的 `X-Cutflow-Session-Changed` 响应头；若请求头被剥离，兼容旧客户端的 API 会按未绑定请求处理，无法提供会话切换竞态保护。示例未替代对实际部署中请求和响应头的端到端验证。

## Caddy 示例

见 [Caddyfile.example](Caddyfile.example)。请替换域名、证书和静态文件路径后使用。

## Nginx 示例

见 [nginx.conf.example](nginx.conf.example)。请替换域名、证书、静态文件路径和代理地址后使用。

## 仍未完成的放行条件

- 账号开通/恢复、远程邀请码管理、完整操作审计和公网级限流。
- 多数据库之间的原子引用/故障边界和跨进程异常恢复验证。
- 完整删除闭环、残留清理证据和备份/物理介质核验。
- 真实设备、真实素材、字幕视觉质量和性能/成本验收。
