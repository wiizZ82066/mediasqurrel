# 图标来源与许可

界面图标随应用在本地提供。

- 松鼠品牌图标根据项目维护者提供的插画去背景制作。网页、README 和 Windows 托盘分别使用 512、120 和 256 像素的透明 PNG。
- `AppIcon.vue` 中的常规操作图标沿用项目原创 SVG，随项目许可分发。
- 扫描图标：ByteDance IconPark **Scanning**（非 FaceScan）。来源 https://github.com/bytedance/IconPark/blob/master/packages/svg/src/icons/Scanning.ts ，Copyright 2019-present Bytedance Inc.，Apache-2.0。仅将运行时组件改写为内联 SVG 并设置静态蓝绿颜色，路径不变。完整许可：`iconpark-apache-2.0.txt`。原仓库已于 2025-12-08 归档；不引入运行时依赖。
- 微博标识：Simple Icons `sinaweibo.svg`，来源 https://github.com/simple-icons/simple-icons/blob/develop/icons/sinaweibo.svg 。下载文件 SHA-256：`44facf47c6bfa06c312c28acda6aa2ed404ef7f68c2897c8f33ad51b6ba94059`。SVG 路径未修改；界面单色着色。
- 抖音音乐标识：Simple Icons `tiktok.svg`，来源 https://github.com/simple-icons/simple-icons/blob/develop/icons/tiktok.svg 。下载文件 SHA-256：`6f54ac8d325faacea8935bdc44cbed60206a6b408641799e5fea1cba7c1a0af7`。用于界面识别抖音下载平台，SVG 路径未修改。

Simple Icons 项目采用 CC0-1.0（完整文本：`simple-icons-cc0.txt`），其免责声明说明项目许可不代表所有品牌图形均获商标授权；原声明保留于 `simple-icons-disclaimer.md`。微博、抖音／TikTok 商标归各自权利人所有。平台标识仅用于说明互操作平台，不表示官方授权、关联或背书。

## 正文中的微博表情

这些是所查看内容的表情，不属于本项目的操作图标。`app/weibo_emoticons.json` 保存 2026-10-10 核验的 338 项名称与静态资源地址：337 项来自微博官方公开配置 https://weibo.com/ajax/statuses/config ，另一个 `[指定能行]` 由官方公开帖子响应 https://weibo.com/ajax/statuses/show?id=PvSWpaoG9 中明确配对的图片补充。图片来源为 `https://face.t.sinajs.cn/t4/appstyle/expression/ext/normal/`。图片版权属于各自权利人，不声明为开源或可自由商用，也不随仓库分发。

本机服务仅在显示已收录表情时读取明确映射的官方 PNG 地址，缓存透明静态图像供后续浏览；不提交缓存、不读取登录态、不把正文发给第三方。未知名称和加载失败均保留原始表情代码。


## 直播录制参考与依赖

- 房间状态接口及清晰度字段映射参考 [SplashedWhite/douyin-recorder](https://github.com/SplashedWhite/douyin-recorder)，MIT，Copyright (c) 2026 SplashedWhite；许可文本保留在 `douyin-recorder-mit.txt`。本项目使用 Python 实现，不引入其 Tauri/Rust 应用。
- 弹幕字段编号参照 [opedium/douyin-live-proto 的协议字段文档](https://github.com/opedium/douyin-live-proto/blob/master/docs/complete_payload_reference.md)，并以真实直播消息验证。使用自行实现的有限字段解析器，不复制生成的协议库；消息传输由 Playwright 打开的正常页面处理。
- [imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg) 通过依赖安装提供 FFmpeg；其包与 FFmpeg 的各自许可证、构建选项随依赖分发。仓库不包含 FFmpeg 二进制。

## 录播播放引擎

HLS.js 1.7.3（https://github.com/video-dev/hls.js/tree/v1.7.3），Apache-2.0；完整许可见 `hls-js-apache-2.0.txt`。按需加载本地打包的 light 版本，不访问第三方播放 CDN。

## 抖音日常读取

`app/douyin_mobile_sign.py` 的请求编码来自 [Ivan494/douyin-live-recorder](https://github.com/Ivan494/douyin-live-recorder/blob/a318f20c215bd3b463d34f0513dfa459b5c7db3f/src/signer/gorgon.py)，MIT，Copyright (c) 2026 Ivan494；完整许可见 `douyin-mobile-mit.txt`。日常作者列表的路径和参数也参考同一版本。本项目自行实现限定作品与作者的读取、现有登录态复用、响应上限与错误处理，不引入该项目的应用、登录界面或批量采集流程。
