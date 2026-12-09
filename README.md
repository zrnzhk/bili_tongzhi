# 哔哩通知台

在 AstrBot 内订阅 B 站开播、下播和空间动态。通过 aiocqhttp 向指定 QQ 群发送文字、链接和图片。

## 安装和使用

1. 在 AstrBot 4.24.1 或更高版本连接 aiocqhttp 实例。打开「插件 → 安装插件」，从链接安装可填 [GitHub 仓库地址](https://github.com/zrnzhk/bili_tongzhi)，从文件安装可上传本插件的 ZIP。
2. 在「哔哩通知台」打开控制面板，刷新 QQ 群列表，为一组 UP 主 UID 和 QQ 群设置开播、下播、动态开关。可粘贴数字 UID、带 `UID：` 的文本或 B 站空间链接。订阅列表显示 UP 主昵称、UID 和头像，资料接口暂不可用时仍可保存订阅。
3. 在消息模板中编辑文案、变量和图片位置。可先预览示例，再选择一个群试发。
4. 如果动态接口提示登录，在面板「B 站账号」中粘贴从浏览器复制的 B 站 Cookie 请求头，其中应有 `SESSDATA`。点「验证并保存」后，校验通过的账号会立即用于后续查询。面板显示登录状态和账号资料，Cookie 输入框保持空白。

初次成功检查用来建立基线。直播接口超时或少返回 UID 时沿用已确认的状态。动态检查覆盖空间动态首页，长时间停机可能错过已经滚出首页的更新。图片下载失败时，消息保留文字和链接。

按群投递的队列保存在 `data/plugin_data/astrbot_plugin_bili_tongzhi/notifications.sqlite3`，发送失败会退避重试，最多尝试六次。控制面板会显示最近的投递结果。

## 参考与许可

插件使用 [MIT](LICENSE)。面板通过 [AstrBot Plugin Pages](https://docs.astrbot.app/dev/star/guides/plugin-views/plugin-page.html) 接入，消息通过 [AstrBot 消息链](https://docs.astrbot.app/dev/star/guides/send-message.html) 发送。

需求设计时对照了三个项目的功能：

- [Lianzy-Baimiao/astrbot_plugin_bililive](https://github.com/Lianzy-Baimiao/astrbot_plugin_bililive) 的 AstrBot 内嵌订阅管理。
- [BB0813/astrbot_plugin_bilibiliobs](https://github.com/BB0813/astrbot_plugin_bilibiliobs) 的直播状态监控。
- [moli-nb/astrbot_plugin_bili_dynamic](https://github.com/moli-nb/astrbot_plugin_bili_dynamic) 的空间动态订阅。

本仓库的界面、插件后端和 Git 历史独立创建。
