# Redmi K40 系统切换

当前禁止执行独立切槽：真机验证发现只交换 boot 属性不足以完成 Qualcomm 切槽，还需同步分区类型 GUID 与 UFS 启动 LUN。手机恢复优先；安装器和生成的切换服务已阻止继续独立切槽及生成已验证标记。以下为开发方案说明，不代表独立启动与双向切换已通过。

原生 Android APK；支持 Magisk 的交互式 Root 授权。首次运行点击“检查设备”，在 Root 管理器中允许授权。当前 Android 保留在原启动槽；APK 仅在常驻 iOS 完成实际启动及数据保留验证后启用切换。

## 安装约束

`../tools/persistent-install.py check` 为只读核验。实际操作分成 `apply-layout`、重启并验证 Android、`install-images`、`test-standalone` 独立启动及数据保留测试、返回 Android 后执行 `mark-verified`。不能跳过真机验证生成成功标记。

布局由原手机的分区表生成，保留 userdata GUID、metadata、其他分区及当前 Android 启动镜像。通过 Android 已解密的挂载点执行 F2FS 在线缩容；确认两份超级块均正确后，依次更新备份和主 GPT。需要当前重要 Android 数据的可恢复备份。启动镜像及分区表备份不等同于用户数据备份。

安装镜像只写新建的 darwin 分区及备用 boot 槽，不主动修改当前 Android 槽。安装器会校验镜像写入范围、哈希、回读和设备身份。切换服务再次核对 Android/iOS 镜像、GPT 和安装权限；校验不通过时拒绝切换。Android OTA 改变镜像或布局后需要重新检查双系统兼容性，不能直接重用旧安装记录。

## 当前 iOS 数据持久化方式

系统文件从 UFS 上的 APFS 镜像读取；启动用的小型 RAM 镜像只包含启动程序和固件。`/private/var` 使用两份 2 GiB 的快照槽，每次保存结束后间隔 60 秒再保存；正常退出最多等待 120 秒。非正常断电可能丢失最近一次保存后的修改。这仍是快照式数据保存，尚非完整的实时可写原生 iOS 数据卷。必须验证设置修改和重启后的保留情况。

## 本地构建

运行 `build.sh`，需要 Android SDK、JDK 以及 SDK build-tools。输出在项目的 `out/redmi-k40/switcher/hakios-switcher.apk`。测试签名仅用于当前开发验证。

## 返回 Android

iOS 运行时长按电源键约 10 秒重启；看到 HACKiOS 引导菜单后，音量键移动到 Android，电源键确认。菜单仅交换 boot A/B 的既有属性并重启，不写 Android 系统或数据分区。返回 Android 后，保持 Android 为默认启动路径，只有在 APK 主动请求时才切换到 iOS。

`update-boot` 可更新小型启动包并保留系统及数据快照；更新后取消验证标记，需重新完成真机验证。安装器发现缩容操作已尝试过时拒绝直接重试，必须先检查真实文件系统和分区表，避免对已经缩小的文件系统重复操作。
