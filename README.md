# heat-aware-only 分支

RocksDB 和 ZenFS 向 FEMU 传入 SST 层级，设备依热度选择算法，并对每次写请求中的 SST 数据段单独编码。

每个分支可独立构建。当前分支的 `scheme.json` 决定设备启动参数，`experiment.py` 选择配套的 FEMU、RocksDB 和 ZenFS。仓库保存了实际改动的源码、补丁和版本信息。构建脚本获取指定的上游版本并应用补丁。

| 分支 | SST 写入路径 |
| --- | --- |
| `baseline` | RocksDB 在主机用 Snappy 压缩，ZenFS 按常规路径写入 |
| `cczns` | 公开 CCZNS 的 RocksDB、ZenFS 与 FEMU 执行设备侧 Zstd 压缩，不使用层级热度 |
| `heat-aware-only` | RocksDB 传递 SST 文件号与输出层级，FEMU 按热度选算法，每个写请求中的连续 SST 数据段独立成帧 |
| `co-design` | 两端沿用相同的热度分流，每个 SST 保持一个编码上下文，ZenFS 选择同热物理区，FEMU 跨区续写并返回写入反馈 |

主机侧基线、Heat-Aware Only 和 Co-Design 共享一份带观测功能的 FEMU。后两组也共享能识别设备模式的 RocksDB/ZenFS，这样可以在相同的数据路径上比较请求级编码与 SST 流式编码。两组的 L0/L1 使用 LZ4，L2 使用 Zstd-1，L3 及更高层级使用 Zstd-5。CCZNS 采用作者公开的实现，开启实际压缩，读取沿用压缩前的数据副本。它自带 NAND 延时和工作线程模型，其余三组使用 FEMU 8.0.0 的 ZNS DRAM 数据路径。

## 构建与启动

以下命令从当前分支的仓库根目录运行。每台机器上的 `LAB` 指向各自的实验目录，构建输出使用新目录。设备端需要 x86-64 Linux、KVM、Python 3.11 或更高版本和 FEMU 编译依赖。客体端还需要 RocksDB、libzbd、Snappy、LZ4、Zstd 等开发库。具体版本、补丁和源码说明见 [controller](controller) 和 [guest](guest)。

在运行 FEMU 的宿主机执行

~~~sh
export LAB="$HOME/zns-lab"
mkdir -p "$LAB"
python3 experiment.py build-device "$LAB/device"
~~~

在配有实验内核和相应模块的 Linux 客体构建 RocksDB、ZenFS、db_bench、YCSB 和校验程序，再制作只读根文件系统。打包脚本使用本机的 busybox、nvme-cli、util-linux、kmod、e2fsprogs 和 Python 3。

~~~sh
export LAB="$HOME/zns-lab"
mkdir -p "$LAB"
python3 experiment.py build-guest "$LAB/guest"
python3 bench/pack_guest.py "$LAB/bundle" --bin-dir "$LAB/guest/bin" --workloads "$LAB/guest/YCSB-cpp/workloads"
~~~

四组实测均使用同一个 CCZNS Linux 5.10.9 内核。实测内核的 SHA-256 为 `41c666a7afad3e25f7af9e7c6c2c204724b8b738527a1ef54c5728b0d1d1c9c0`。现有内核对应 CCZNS 提交 `f94914657b33b0437c81605b3c56ced2c0c70b82` 的 `linux/` 子目录。仓库保留了客体的[内核配置与两处历史 Makefile 差异](kernel)。这个内核提供 CCZNS 的扩展 I/O 接口。重新构建时应将匹配的内核及模块装入用于打包的客体。

把包含 `build.json`、`rootfs.ext4` 和 `vmlinuz` 的整个 `bundle` 目录复制到 FEMU 宿主机。在宿主机生成当前分支的机器配置并执行读回校验。每次调用都会启动独立虚拟机，重新创建内存中的 FEMU 命名空间。只读启动盘与每轮结果盘分别挂载。

~~~sh
python3 experiment.py configure --qemu "$LAB/device/build/qemu-system-x86_64" --bios "$LAB/device/src/pc-bios" --bundle "$LAB/bundle" --output "$LAB/config"
scheme=$(python3 -c 'import json; print(json.load(open("scheme.json"))["scheme"])')
python3 bench/run_vm.py "$LAB/config/$scheme-verify.json" verify "$LAB/verify-$scheme" --records 2048 --trial 0
python3 bench/run_vm.py "$LAB/config/$scheme.json" db-fillrandom "$LAB/trial-$scheme" --records 65536 --operations 32768 --seed 73
~~~

两种热度方案的功能校验将模拟物理区缩到 64 KiB，并额外采集物理输出。可用 `python3 controller/verify_capture.py "$LAB/verify-$scheme/device.jsonl" --capture "$LAB/verify-$scheme/physical.bin"` 独立解码。正式负载使用 128 MiB 逻辑区和默认物理区大小，关闭物理归档。

用当前分支的 `python3 bench/verify_path.py RUN_DIR` 可以复核已有运行。脚本检查主机压缩参数和 FEMU 设备事件。两种热度方案还按每次 SST 的创建与关闭核对帧边界和有效字节，同一文件号在数据库重开后再次使用时单独计数。

## 四组对照与原始记录

将四个分支生成的机器配置集中在同一个目录，分别指向对应二进制、固件和客体包。以下命令串行完成 6 个 db_bench 负载和 5 个 YCSB 负载，每轮随机安排负载顺序和组内顺序。三轮分别使用种子 73、74、75。已完成的运行带有 `validated` 标记，结果目录中的 `suite.json` 记录执行顺序、参数和镜像哈希。

~~~sh
python3 bench/run_matrix.py "$LAB/config" "$LAB/suite" --records 65536 --operations 32768 --repeats 3
python3 bench/collect.py "$LAB/suite/runs" "$LAB/tables" --require-repeats 3
~~~

四组向客体暴露 96 个 128 MiB 逻辑区和 4 KiB LBA。虚拟机有 4 个 vCPU 和 3 GiB 内存，前台负载使用单线程，值长为 1,024 字节。共用 2 MiB 写缓冲、2 MiB 目标 SST、4 MiB 层级基准容量和 L0 触发阈值 4。db_bench 的覆盖和随机更新分别接在顺序或随机建库之后。YCSB 分别保留 load 和 run，run 的 A、B、C、F、Write-heavy 分别为 50% 读/50% 更新、95% 读/5% 更新、纯读、50% 读/50% 读改写、纯更新。

每次运行的 `guest/logs` 保存原始输出，`guest/commands.json` 保存实参、时间和退出码，`provenance.json` 保存控制器、内核和客体程序哈希，`device.jsonl` 保存模拟设备事件。吞吐和每类操作的 P99 来自对应阶段的工具输出。YCSB 的吞吐以事务数计。Workload F 的一次读改写会在 READ 和 UPDATE 直方图中各贡献一个样本，因此两者分别报告 P99。RocksDB 层写放大按同阶段的（flush 写出字节 + compaction 写出字节）/ RocksDB 用户写入字节计算，分母为零时留空。设备表统计整次虚拟机运行，含准备和重开读。CCZNS 和新方案各自的设备计数口径见 [controller/README.md](controller/README.md)。
