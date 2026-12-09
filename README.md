# 哔哩通知台

在 AstrBot 内订阅 B 站开播、下播和空间动态。通过 aiocqhttp 向指定 QQ 群发送文字、链接和图片。

## 安装和使用

1. 在 AstrBot 4.24.1 或更高版本连接 aiocqhttp 实例。打开「插件 → 安装插件」，从链接安装可填 [GitHub 仓库地址](https://github.com/zrnzhk/bili_tongzhi)，从文件安装可上传本插件的 ZIP。
2. 在 WebUI 左侧「扩展功能 → 哔哩控制台」刷新 QQ 群列表，添加 UP 主和接收群。可粘贴数字 UID、带 `UID：` 的文本或 B 站空间链接。「直播」同时接收开播和下播提醒，「动态」单独设置。订阅列表显示 UP 主昵称、UID 和头像。
3. 在「通知模板」编辑文案、变量和图片位置，再预览或试发到群。直播模板用 `{action}` 显示开播或下播。动态模板第一行默认显示 `发布时间：{published_at}`，时间按北京时间显示。
4. 在「动态屏蔽词」中每行填写一个广告词并保存。动态标题或正文（含转发内容）包含任一屏蔽词时跳过推送，英文字母按不区分大小写匹配。清空并保存即可关闭过滤。
5. 如果动态接口提示登录，在「B 站账号」中粘贴从浏览器复制的 B 站 Cookie 请求头，其中应有 `SESSDATA`。点「验证并保存」后，校验通过的账号会立即用于后续查询。

## 默认指令

在机器人所在的 QQ 群发送指令。新增和取消由群主、群管理员或 AstrBot 管理员操作，群成员可以查看本群订阅。群内指令和「哔哩控制台」使用同一份订阅。

- `/哔哩通知` 或 `/哔哩通知 帮助` 查看指令用法和管理入口。
- `/哔哩通知 订阅 38527014` 给本群订阅该 UP 主的直播和动态。支持用 B 站空间链接替换 UID。
- `/哔哩通知 订阅 38527014 动态` 只订阅动态。末尾也可填写 `直播` 或 `全部`。
- `/哔哩通知 列表` 查看本群的 UP 主昵称、UID 和通知类型。
- `/哔哩通知 取消订阅 38527014` 取消这个 UP 主在本群的订阅。

`/bili` 是同一组用法的快捷别名。若装有其他使用 `/bili` 的插件，使用 `/哔哩通知`。如果修改了 AstrBot 唤醒前缀，请把示例中的 `/` 换成实际前缀。

## 从 1.1 升级

已有订阅中开启了开播或下播的行会显示为「直播」开启。原来的直播自定义模板会继续使用，保存新的直播模板后开播和下播共用这份模板。升级会为原有动态模板补上发布时间首行，达到正文长度上限的模板可以手动调整。

初次成功检查用来建立基线。直播接口超时或少返回 UID 时沿用已确认的状态。动态检查覆盖空间动态首页，长时间停机可能错过已经滚出首页的更新。图片下载失败时，消息保留文字和链接。

按群投递的队列保存在 `data/plugin_data/astrbot_plugin_bili_tongzhi/notifications.sqlite3`，发送失败会退避重试，最多尝试六次。控制面板会显示最近的投递结果。

## 参考与许可

插件使用 [MIT](LICENSE)。面板通过 [AstrBot Plugin Pages](https://docs.astrbot.app/dev/star/guides/plugin-views/plugin-page.html) 接入，消息通过 [AstrBot 消息链](https://docs.astrbot.app/dev/star/guides/send-message.html) 发送。

需求设计时对照了三个项目的功能：

- [Lianzy-Baimiao/astrbot_plugin_bililive](https://github.com/Lianzy-Baimiao/astrbot_plugin_bililive) 的 AstrBot 内嵌订阅管理。
- [BB0813/astrbot_plugin_bilibiliobs](https://github.com/BB0813/astrbot_plugin_bilibiliobs) 的直播状态监控。
- [moli-nb/astrbot_plugin_bili_dynamic](https://github.com/moli-nb/astrbot_plugin_bili_dynamic) 的空间动态订阅。

本仓库的界面、插件后端和 Git 历史独立创建。
