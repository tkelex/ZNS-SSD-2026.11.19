# FEMU 设备端

基线、Heat-aware-only 和 Co-Design 使用同一个 FEMU 8.0.0 二进制。CCZNS 使用论文作者公开的 FEMU 和配套的 Linux、RocksDB、ZenFS。两份源码及其精确版本见 [SOURCES.lock](SOURCES.lock)。两份补丁均从干净源码生成，完整改动文件保存在 [modified](modified)。

## 构建

在 Linux 上准备 FEMU 上游编译依赖、Python 3、Ninja、GNU patch、GLib、zlib、libzstd 开发包和 liblz4 运行库。新控制器使用 LZ4 Frame API，可安装 liblz4-dev，也可让构建脚本下载并核对锁定版本的头文件。从本目录执行以下命令，在新目录中构建当前分支的设备端。

~~~sh
python3 ../experiment.py build-device "$PWD/build-device"
~~~

已有 FEMU 发布包时，可以用 FEMU_ARCHIVE 指定本地归档。已有 CCZNS Git 仓库时，可以用 CCZNS_GIT 指定其目录。脚本读取指定提交的 FEMU 子树，构建产物位于各自的 build/qemu-system-x86_64，配套固件位于 src/pc-bios。源码构建出的二进制可能因编译器和绝对调试路径而有不同哈希。

## 启动和分组

四组正式实验使用相同的设备几何。公共设备参数为 femu,devsz_mb=12288,femu_mode=3,lba_index=3,queues=4,multipoller_enabled=0，向隔离的 guest 暴露 96 个 128 MiB 逻辑区，总容量 12 GiB，LBA 为 4 KiB。早期小规模联调使用 devsz_mb=4608，共 36 个逻辑区。该配置在 65,536 条随机插入时遇到 ZenFS 分区分配失败，因此四组正式实验统一改用 96 区并重新校验。设置 SSTLAB_PAGEABLE=1，可在普通账户下由宿主按需分配设备 DRAM。若省略该环境变量，FEMU 沿用 mlock。每轮应使用新的不可重名日志路径。

| 组别 | 可执行文件 | 设备附加参数或环境 | 写入和读回 |
| --- | --- | --- | --- |
| Baseline | FEMU 8.0.0 加实验补丁 | SSTLAB_MODE=baseline | 按原逻辑偏移保存及返回原始字节 |
| CCZNS | 公开 CCZNS 加小容量配置补丁 | space_amp=4,num_master=1,num_worker=2,fixed_compression_ratio=0 | 真正执行公开 Zstd 压缩路径，按公开方法从扩展内存的压缩前副本响应读取 |
| Heat-aware-only | 与 Baseline 相同 | SSTLAB_MODE=heat-only | 每个设备请求中的连续 SST 数据段单独生成完整帧，物理区共享 |
| Co-Design | 与 Baseline 相同 | SSTLAB_MODE=codesign | 每个 SST 保持一个编码上下文，按已获 ZenFS 授权的同热物理区链写入，关闭时写入帧尾 |

热数据来自 L0/L1，使用 LZ4。L2 使用 Zstd-1，L3 及更高层使用 Zstd-5。可用 SSTLAB_ZSTD_WARM 和 SSTLAB_ZSTD_COLD 调整两个 Zstd 等级。两个新方案均从模拟物理区的编码字节恢复正常 NVMe Read，再与最初 DMA 输入的 CRC32 对照。逻辑地址、有效数据、对齐尾字节和非 SST 数据均可按原地址读回。对齐尾字节原样存放。

CCZNS 仍向其定制内核暴露每 4 KiB 的 64 字节带外元数据，执行公开 NAND 时间模型。小容量配置将逻辑区改为 128 MiB，FTL 仅为实际暴露的区建立索引。补丁将真实的 I/O 返回值放入完成队列，并记录压缩长度、页对齐后的字节和读副本分支。其余三组沿用 FEMU 8.0.0 ZNS 的 DRAM 数据路径。跨控制器的吞吐还受这两种时序模型和 CCZNS 专用工作线程影响。新方案统计的 media_bytes 是模拟物理区内实际保存的字节，不能由此推导 NAND program 次数。所有模拟设备的数据生命周期均为本次虚拟机运行。两种热度方案在逻辑区重置时移除该区的地址映射，当前实现没有模拟物理区垃圾回收。随机读在一次 NVMe 命令内按需要从相应帧开头解码。

## 主机和设备的约定

两种新方案仍通过标准 pwrite 和 NVMe Read/Write 传输数据。ZenFS 先用同步 NVME_IOCTL_ADMIN_CMD 注册下次写入的逻辑字节范围、有效长度、RocksDB 文件号和输出层级。设备用区间交集处理拆分写、合并写以及一条读命令横跨多个片段的情况。ZenFS 通过普通写命令传入 SST 数据一次。Co-Design 在压缩过程中遇到物理边界时，将当次编码的剩余字节接着写入 ZenFS 已选定的下一区，文件的编码状态随文件持续。

控制命令使用 opcode 0xC0 和 nsid 1。cdw10 高 16 位为 0x5354，位 8–15 表示层级，低 8 位指定操作。文件号以低、高 32 位分别放在 cdw14、cdw15。下表的 result 是 NVMe CQE 的结果字段。传输失败另由 NVMe status 报告。

| 操作 | 输入 | 成功结果 |
| --- | --- | --- |
| 1 REGISTER | cdw11/12 为设备逻辑字节偏移低/高位，cdw13 为含对齐尾部的写入长度，cdw2 为有效长度 | 0 表示登记完成。1 表示需要主机增加同热授权，此时设备尚未接收数据 |
| 2 CLOSE | 文件号 | 0 表示帧尾已写完。1 表示主机须增加帧尾空间后重试 |
| 3 VERSION | 无 | 0x53540002 |
| 4 INFO | cdw11 指定查询项 | 0 查询模式（0 为 Heat-aware-only，1 为 Co-Design），1 查询物理区数，2 查询单区字节数，3 查询指定热类的可用授权字节，4 查询 cdw12 所指物理区的状态（0 空闲，1 已授同热，2 不可选） |
| 5 GRANT | cdw11 为 ZenFS 主动挑选的物理区号 | 0 表示接受，1 表示该区已被其他用途占用 |
| 6 FEEDBACK | 文件号、cdw11 查询项 | 0 返回最后物理区号，1 返回物理换区次数，2/3 返回已接收有效字节数低/高位。关闭后仍可查询 |

Co-Design 按登记范围原子预留足以应付编码膨胀和内核拆写的空间。预算等于 valid + ceil(allocated / 4096) × 256 + 512，关闭前保留至少 64 字节写帧尾。预留量影响何时需要申请后续区。压缩率和媒介字节均从实际编码输出计量。设备只根据授权先后顺序使用同一热类的区。非 SST 数据和对齐尾字节使用单独的原始数据池。多个 SST 可以共享同热区。

## 采集和复核

SSTLAB_TRACE 指定 JSONL 文件。两个新方案会记录登记、写入片段、逻辑位置、真实编码长度、物理区号/区内偏移/长度、读回译码和逻辑区重置。Co-Design 还记录 host_grant 和文件反馈。SSTLAB_CAPTURE 可另外记录每一段真实写入媒介的字节，包含帧头、帧尾和实际尾部填充。归档是按写入顺序追加的物理字节备份。正常读取仍访问设备自己的模拟物理区和映射表。

~~~sh
python3 verify_capture.py device.jsonl --capture physical-records.bin
~~~

独立校验器使用系统 LZ4 和 Zstd 库重新解码，核对每段长度、初始输入 CRC、实际区内边界、Co-Design 主机授权以及完整帧结束位置。省略 --capture 可汇总已有 JSONL。跨区功能测试可单独设置 SSTLAB_PHYSICAL_ZONE_BYTES=65536。该设置只改变新模型的物理区大小。默认物理区与逻辑区均为 128 MiB。功能测试应单列，比较性能时使用相同几何配置。

check_store.c 是独立的设备组件检查。它覆盖三种热度、拆分写、混合读、尾部填充、主机显式授区、跨物理区、文件关闭反馈以及重置前一逻辑区后的读回。并发检查让两个文件同时登记同热区容量，在两份有效负载都未传输时检查额度和范围冲突，再由两个线程各自写入并校验读回。组件检查可在装有 liblz4-dev 的 Linux 环境运行。

~~~sh
cc -std=c11 -pthread -g -O1 -fsanitize=address,undefined -fno-omit-frame-pointer \
   $(pkg-config --cflags glib-2.0 libzstd) sst_store.c check_store.c \
   -o check_store -l:liblz4.so.1 $(pkg-config --libs glib-2.0 libzstd zlib)
SSTLAB_PHYSICAL_ZONE_BYTES=4096 ./check_store heat-only
SSTLAB_PHYSICAL_ZONE_BYTES=4096 ./check_store codesign
~~~

在实验使用的单 namespace、单轮询器和 4 KiB LBA 下，控制器用同一把锁处理登记、真实写入、ACK 和逻辑区重置。空间不足时，登记返回“需增授”，客体尚未发送有效负载。已开始写入后若编码、物理分配或 CRC 校验失败，设备会将本轮标为失败并拒绝后续数据读写。此时应保留错误日志，结束该轮，从干净内存盘重新运行。

源文件遵循上游 QEMU/FEMU 的 GPL-2.0-or-later 条款。完整许可证和涉及固件等组件的上游说明分别见 [COPYING](COPYING) 和 [UPSTREAM-LICENSE](UPSTREAM-LICENSE)。
