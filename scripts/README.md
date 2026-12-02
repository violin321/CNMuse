# CNMuse 运维脚本

CNMuse 当前采用 **CD2 暂存区 + MDC-NG Watcher** 的解耦协作方式：

1. CNMuse 将离线任务提交到 CD2 暂存目录；
2. CNMuse 只在确认主视频后移动并规范命名到媒体库目录；
3. MDC-NG 在 NAS 端通过目录监控自动刮削。

旧版 `url.txt`、SSH、`docker exec` 直通脚本已废弃，不要重新启用。若需要查看 MDC-NG 结果，请使用其 Watcher 日志或配置回调到 `/api/webhook/mdcng`；回调只负责确认结果，不负责发起刮削。

## Emby 只读身份对账

```bash
python scripts/audit_emby_reconciliation.py
```

脚本会把 CNMuse 旧短番号、MDC 解析别名、Emby 多文件候选和“刮削成功但没有唯一 Emby 条目”的记录列出来；只读，不会改数据库、重推 CD2 或认领候选。
