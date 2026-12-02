# 托盘图标

Windows 托盘直接加载本地 PNG。品牌图标与网页共用同一幅松鼠插画，菜单操作图标来自界面的 SVG。

| 资产 | 来源 | 尺寸与处理 |
| --- | --- | --- |
| `squirrel-tray.png` | [网页松鼠图标](../../frontend/public/squirrel.png) | 同一透明画布导出的 256 × 256 PNG，也用于 Windows 后台进程图标 |
| `tray/download.png`、`library.png`、`tasks.png`、`subs.png`、`settings.png`、`folder.png` | [`frontend/src/components/AppIcon.vue`](../../frontend/src/components/AppIcon.vue) 对应的图标分支 | 64 × 64 透明 PNG，保留原图形与配色 |
| `tray/close.png` | 同一组件的 `close` 分支 | 64 × 64 透明 PNG，将描边从 `#758394` 改为退出操作使用的红色 `#ff3b30` |

菜单图标先用离线 Chromium canvas 将 SVG 渲染为 256 × 256，再用 Pillow 的 `Image.Resampling.LANCZOS` 缩放到 64 × 64。修改对应 SVG 后应同步更新菜单 PNG。
