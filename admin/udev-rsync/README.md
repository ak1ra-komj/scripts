# udev-rsync

把一块数据盘的文件系统整盘 1:1 镜像到专用目标盘（例如离线冷备盘）。目标盘插入后，
`udev` 按文件系统 UUID 触发 `udev-rsync@<profile>.service`，服务挂载目标盘、执行
`rsync`，无论成功、失败或收到终止信号都在退出时 `sync -f` 并卸载。

这是整盘文件级镜像，不做快照、不管理 restic 仓库结构。工具不会自动分区或格式化任何磁盘，
目标盘需提前准备好文件系统（默认 XFS）。

## 特点与文件

| File | 说明 |
| --- | --- |
| `udev_rsync.py` | 单文件纯 Python 3.11+ 标准库工具，同时负责 profile 管理与运行时执行 |
| `udev-rsync.example.toml` | TOML profile 配置示例 |
| `test_udev_rsync.py` | 标准库 `unittest` 测试集 |

零第三方依赖，可直接使用仓库自带安装命令部署到 `/usr/local/bin`：

```sh
just install admin/udev-rsync/udev_rsync.py
# 或远程部署：
just install-remote HOST admin/udev-rsync/udev_rsync.py
```

执行 `install` 子命令时，脚本会自动把自己复制一份到 `/usr/local/libexec/udev-rsync/udev_rsync.py`
供 systemd 调用，因此不依赖仓库目录长期存在。

## 前置条件

- 目标主机：Linux + systemd + udev，已安装 `/usr/bin/python3`（>= 3.11）、`rsync`、
  `util-linux`（`findmnt`、`blkid` 等）。
- 源盘：已挂载的文件系统，例如 `/mnt/data`，配置中填入其文件系统 UUID。
- 目标盘：已格式化（默认 XFS）且未挂载，将其文件系统 UUID 填入 `target.uuid`。

## 配置

```sh
cp udev-rsync.example.toml data.toml
$EDITOR data.toml
```

最小配置：

```toml
[source]
path = "/mnt/data"
uuid = "01234567-89ab-4cde-8f01-23456789abcd"

[target]
uuid = "<目标盘文件系统 UUID>"
```

可选配置及默认值：

| Key | Default | 说明 |
| --- | --- | --- |
| `target.fstype` | `"xfs"` | 目标盘文件系统类型 |
| `target.mount` | `"/mnt/udev-rsync/<profile>"` | 临时挂载点，由 `install` 创建（`0700 root:root`） |
| `target.mount_options` | `["noatime", "nosuid", "nodev", "noexec"]` | 传给 `mount -o` 的挂载选项列表 |
| `target.spindown` | `false` | 同步并卸载成功后，尝试对整盘执行 `hdparm -y` 进入待机停转（best-effort） |
| `rsync.args` | `["--archive", "--numeric-ids", "--acls", "--xattrs", "--delete", "--one-file-system", "--stats"]` | 传给 `rsync` 的参数列表（原生支持含空格参数） |
| `notify.command` | 未启用 | 任务结束后执行的外部通知命令列表（不经过 shell，支持占位符与 `UDEV_RSYNC_*` 环境变量） |
| `notify.on` | `["success", "failure"]` | 触发通知的事件列表（可选 `"success"` / `"failure"`） |
| `notify.timeout` | `30` | 通知命令超时秒数（`1`–`90`） |
| `notify.env` | `{}` | 传给通知子进程的额外环境变量（如 `HTTP_PROXY`、`HTTPS_PROXY`） |

`[notify]` 示例（配合外部 `apprise` CLI，无需给系统 Python 安装第三方依赖）：

```toml
[notify]
command = [
  "apprise",
  "--config", "/etc/udev-rsync/apprise.yml",
  "-t", "udev-rsync {profile}: {status}",
  "-b", "{message}",
]

# 可选：为通知子进程注入代理等环境变量
# [notify.env]
# HTTP_PROXY = "http://127.0.0.1:7890"
# HTTPS_PROXY = "http://127.0.0.1:7890"
# NO_PROXY = "localhost,127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
```

支持的占位符包括 `{profile}`、`{status}`、`{exit_code}`、`{duration}`、`{hostname}`、`{source}`、
`{target_uuid}`、`{message}`（仅替换已知占位符，不会破坏 JSON/URL 中的花括号），同时会导出同名
`UDEV_RSYNC_*` 环境变量。配置了 `[notify]` 的 profile 在 `install` 时会自动按 `0600 root:root`
安装，且日志中绝不会打印完整命令行参数；仍建议优先把凭据放在 `0600` 的外部配置文件（如 `apprise.yml`）中。

profile 名来自文件名：`data.toml` 对应 `udev-rsync@data.service`，只允许 `[a-z0-9_-]`，
长度 1-32，首字符为 `[a-z0-9]`。UUID 大小写不敏感，加载时会自动规范化为小写。

## 使用

```sh
./udev_rsync.py check data.toml
sudo ./udev_rsync.py install data.toml
./udev_rsync.py list
sudo systemctl start udev-rsync@data.service
journalctl -u udev-rsync@data.service -f
```

- `install` 幂等，重复执行即更新 profile 与已安装的运行时副本。
- 安装后，插入匹配 `target.uuid` 的目标盘会自动触发服务；开机时盘已插着也会触发一次。
- 安装或更新时如果目标盘当前已插着，不会自动触发，需手动执行 `systemctl start` 测试。
- 移除 profile：

```sh
sudo ./udev_rsync.py remove data
```

移除最后一个 profile 时会一并清理共享的运行时副本和 systemd unit 模板，保留挂载点目录。
如果目标盘当前已插入，移除规则后需重新插拔一次以清除现有 udev 属性。

## 安全行为

- 目标盘按 UUID 识别；`UDISKS_IGNORE=1` 在 `add|change` 上均生效，防止 udisks 在挂载或卸载后抢挂。
- 运行前检查 `source.path` 确实是单一挂载点且 UUID 匹配；含 `--delete` / `--del` 等删除参数时若源目录为空则拒绝执行；配置校验会拒绝 `--remove-source-files` / `--remove-sent-files` 等会删除源端数据的参数。
- 通过 `blkid` 校验目标 UUID 唯一对应一块设备（防止克隆盘重复 UUID 误挂）且文件系统类型匹配；若设备或挂载点已被挂载则拒绝执行。
- 挂载后通过 `findmnt -J` 二次核对挂载点的 UUID 与文件系统类型；仅清理本次执行挂载的文件系统，挂载失败时不会误卸其他进程的挂载。
- `fcntl.flock` 防止重复 udev 事件并发执行；重复触发会记录日志并跳过。
- `install` / `remove` 通过 `systemctl show -p ActiveState`（覆盖 `Type=oneshot` 的 `activating`/`deactivating` 状态）与 `flock` 双重拦截运行中的任务；`remove` 还会拦截目标挂载点仍处于挂载状态的 profile，要求操作者先手动卸载；`install` 中途失败时会尽力回滚本次新建或替换的文件。
- 收到 `SIGINT`/`SIGTERM`/`SIGHUP` 或发生异常时，先终止 `rsync` 子进程，再在屏蔽信号状态下执行 `sync -f` 和 `umount`（最多重试 3 次，不使用 `umount -l`）；正常同步完成后若卸载失败则返回失败。
- `rsync` 所有非零退出码（包括退出码 `24`：同步过程中有源文件消失）均视为失败并保留原始退出码，不按完全成功上报。
- 开启 `target.spindown = true` 时，仅在同步成功且卸载完成后执行：先通过 `lsblk` 和 `/proc/swaps` 确认父整盘及其分区均无挂载、活跃 swap 或依赖块设备（如 LVM/LUKS/RAID），再以 best-effort 方式执行 `hdparm -y`；无法确认安全或停转失败只记录 warning，不覆盖同步结果。
- `[notify]` 钩子在 `sync` + `umount`（以及可选 `spindown`）之后以 best-effort 方式执行，超时或失败只记 warning，不影响服务退出码；因锁冲突跳过的重复触发不会发送通知。
- 目标文件系统根目录就是镜像目标，默认含 `--delete`，目标盘应专用于该 profile，不要混放其他数据。

## 注意事项

- **相同 FS UUID 冲突与应急逃生**：
  - 常见于 `dd` / `xfs_copy` 克隆盘未重置 UUID、Btrfs 多盘卷、多路径设备或旧版 mdadm 0.90/1.0
    成员盘（现代 mdadm 1.2 成员盘的 `ID_FS_TYPE` 为 `linux_raid_member`，不会误触发 XFS 规则）。
  - 若已有同 UUID 的两块盘先后接入：前一次同步仍在运行时 systemd 与 `flock` 会跳过重复触发；
    前一次同步已结束且两盘同时在线时，`blkid` 会检测到多个同 UUID 设备并直接拒绝挂载报错。
    注意不要在两块同 UUID 盘同时在线时热拔正在同步的那块盘，否则 `/dev/disk/by-uuid/<uuid>`
    可能切向另一块盘导致 `BindsTo` 不触发自动停止。
  - **临时止血（推荐，无需改文件或重插盘）**：
    ```sh
    sudo systemctl stop udev-rsync@<profile>.service
    sudo systemctl mask --runtime udev-rsync@<profile>.service  # 本次开机生效；去掉 --runtime 为持久化封禁
    # 恢复时：
    sudo systemctl unmask udev-rsync@<profile>.service
    ```
    如需一键拦住所有 profile，可 `systemctl mask --runtime udev-rsync@.service`。
  - **彻底移除**：优先用 `sudo ./udev_rsync.py remove <profile>`；若脚本不在手边，直接删除下方
    “安装到系统后的文件”中该 profile 对应的 `.toml`、`.rules` 和 `10-device.conf` 并执行
    `sudo systemctl daemon-reload && sudo udevadm control --reload` 效果完全等价。
  - **根治方法**：对克隆盘重新生成文件系统 UUID（XFS：`sudo xfs_admin -U generate /dev/sdX`；
    ext4：`sudo tune2fs -U random /dev/sdX`）。
- 如果源目录里有正在写入的 restic-rest-server 仓库，本工具不会自动停写或检查 restic 锁；请在冷备窗口内避免客户端写入或 prune。
- 默认 `--one-file-system` 不会跨源盘内部的子挂载点备份。
- 如果启用 `target.spindown = true`，需确保已安装 `hdparm`；注意 `hdparm -y` 仅让直连 SATA/HBA 机械盘进入待机，部分 USB 桥接盒不支持 SAT 透传，且 `smartd` 等后台轮询可能会再次唤醒磁盘。
- 如果在外部通过 systemd `OnSuccess=` / `OnFailure=` 衔接通知，也可以不配置 `[notify]`，按需任选其一。
- 安装到系统后的文件：

| Path | 说明 |
| --- | --- |
| `/etc/udev-rsync/profiles/<profile>.toml` | profile 配置 |
| `/usr/local/libexec/udev-rsync/udev_rsync.py` | systemd 调用的运行时副本 |
| `/etc/systemd/system/udev-rsync@.service` | systemd 模板单元 |
| `/etc/systemd/system/udev-rsync@<profile>.service.d/10-device.conf` | 设备绑定 drop-in |
| `/etc/udev/rules.d/80-udev-rsync-<profile>.rules` | udev 触发规则 |

## 测试

```sh
python3 -m unittest discover -s admin/udev-rsync -v
```
