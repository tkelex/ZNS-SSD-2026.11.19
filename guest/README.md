# RocksDB、ZenFS 和 YCSB 客体程序

四组使用三套客体程序。Heat-Aware Only 与 Co-Design 共用同一份二进制，由 FEMU 报告模式。每组在独立数据库和独立命名空间上执行。表中客体目录名对应实验二进制清单中的组名。

| 实验分支 | 客体目录 | 数据库与文件系统 | 主机 SST 压缩 |
| --- | --- | --- | --- |
| `baseline` | `baseline` | RocksDB 8.11.3、ZenFS v2.1.5 | Snappy |
| `cczns` | `cczns` | CCZNS 公开仓附带的 RocksDB 8.11.0、ZenFS 和 Linux 5.10.9 | 关闭，由 CCZNS 设备处理数据块 |
| `heat-aware-only` | `sst` | RocksDB 8.11.3、带 SST 元数据的 ZenFS | 关闭，设备按请求编码 |
| `co-design` | `sst` | 与 Heat-Aware-Only 相同 | 关闭，设备保留 SST 的流式编码状态 |

## 公开来源与构建

| 组件 | 公开提交 |
| --- | --- |
| RocksDB 8.11.3 | [facebook/rocksdb，c2467b14](https://github.com/facebook/rocksdb/tree/c2467b141e840fdba5b3a1810763043e56449fb9) |
| ZenFS v2.1.5 | [westerndigitalcorporation/zenfs，a2c3e4e9](https://github.com/westerndigitalcorporation/zenfs/tree/a2c3e4e92c8ee1daac07024ad7fad822beeea523) |
| CCZNS | [yingjia-wang/CCZNS，f9491465](https://github.com/yingjia-wang/CCZNS/tree/f94914657b33b0437c81605b3c56ced2c0c70b82) |
| YCSB-cpp | [ls4154/YCSB-cpp，b8e5cc14](https://github.com/ls4154/YCSB-cpp/tree/b8e5cc1446a3df02f09d045b045434bdebf27405) |
| HdrHistogram_c | [HdrHistogram/HdrHistogram_c，733b470e](https://github.com/HdrHistogram/HdrHistogram_c/tree/733b470eced028fac82a3cbfd064f2dcf545c6bc) |

`build-guest.sh` 接受分支名和一个尚未创建的输出目录，在 Linux 上下载固定提交，应用本组补丁，构建 `db_bench`、`zenfs`、`verify` 和 `ycsb`。构建需要 Git、GNU Make、C/C++ 工具链、pkg-config、gflags、libzbd ≥ 1.5.0，以及 Snappy、zlib、bzip2、LZ4、Zstandard 和 NUMA 的开发头文件与链接库。实验 guest 使用 GCC 12.4.0。YCSB 的 HdrHistogram_c 从子模块中的七个 C 源文件构建。

```sh
JOBS=2 python3 ../experiment.py build-guest /var/tmp/build-guest
```

各分支均包含构建脚本、`verify.cc`、`patches/ycsb-measurement.patch` 及其许可证。CCZNS 分支另有 `patches/cczns-read.patch`，两种热度方案另有 `patches/rocksdb-sst.patch` 和 `patches/zenfs-sst.patch`。当前分支的完整改动文件位于 `sources/`，组件的原始许可证位于 `licenses/`。

### 源码与实验二进制的对应关系

`audit-sources.py` 从上表固定提交下载当前分支补丁涉及的文件，检查 Git blob，再执行 `git apply --check` 和 `git apply`，比较应用后的文件与 `sources/`。四个分支合计涉及四个组件的 16 个改动文件，各组件的核对结果见 `public-source-audit.json`。

实验二进制使用了已有的两份发行版静态库，每份含 339 个成员。基线 `db_bench` 取自原 RocksDB 8.11.3 构建并剥离调试符号。其余受影响的 RocksDB 和 ZenFS 编译单元重新编译，链接时先提供新对象，再链接对应版本的静态库。CCZNS 旧工作区有两个文件曾关闭设备压缩，本次从公开 Git 对象取回这两个文件后重新编译。所有 YCSB 核心对象、各版本的绑定、HdrHistogram_c、三套 ZenFS 工具和验证程序均重新构建。

对实际编译单元和相关头文件的源文件检查，基线有 910 个文件与公开 Git 对象一致，CCZNS 有 908 个一致，余下两个即上段所列的替换文件。`util/build_version.cc` 由 RocksDB 构建系统生成。详见 `build-input-audit.json`。这次对实验二进制采用增量链接。公开源码构建脚本从空目录全量构建，不读取 guest 中的旧静态库。正式使用的每个二进制文件的长度和 SHA-256 见 `guest-binaries.json` 和客体目录中的 `SHA256SUMS`。

## SST 写入与 CCZNS 兼容性

RocksDB 在 flush 的 `BuildTable` 和 compaction 的 `OpenCompactionOutputFile` 中，将真实文件号和输出层写入 `FileOptions::io_options.property_bag`。直接 I/O 补页时，`WritableFileWriter` 另传该次写入的有效字节数。ZenFS 按实际写指针向 FEMU 登记区间，随后正常调用 `pwrite`，关闭 SST 时发送结束命令。协议使用 vendor admin opcode `0xc0`，版本返回值为 `0x53540002`。WAL 和 ZenFS 元数据仍走普通 I/O。

两组新方案使用相同的层级划分。L0 和 L1 为 Hot，使用 LZ4。L2 为 Warm，默认使用 Zstandard 级别 1。L3 及更深层为 Cold，默认使用 Zstandard 级别 5。两个 Zstandard 级别可在设备端配置。

Co-Design 的 ZenFS 根据热度查询同类设备物理区的剩余容量。容量不足时，ZenFS 枚举可用区并选定具体物理区编号。主机在发送数据前为可能的跨区输出预先授予空间，设备随后沿获授区接着写。每份原始数据仅传一次。不同 SST 的数据写入可以并行，选区与容量预留由互斥锁保护。两种新方案均记录 `SST_HOST_ACK`，将设备实际接收的有效字节数与本文件的提交数逐一核对。`last_zone` 和 `switches` 包含结束帧的落盘位置与切区次数。Co-Design 另记录 `SST_HOST_GRANT`。逻辑 ZNS 区由原有 ZenFS 管理，与这里的设备物理区有各自的编号。

CCZNS 客体使用公开实现的 4 KiB LBA、64 字节 OOB 元数据、压缩写和设备解压读协议，需要启用 flush/compaction 直接写与直接读。保留了公开 FEMU 的原始读回方式，设备在预留空间中保存压缩前的数据。客体补丁修复了未对齐普通读取在稀疏 WAL 中的页首偏移与复制长度、跨 extent 的 OOB 缓冲区扩容，以及 flexible read 返回多个块时当前索引块的提取与预取命中判断。原有的设备压缩写、解压读命令和多块预取都保留。实验 guest 的 5.10.9 内核与公开树下构建的 bzImage 逐字节相同，SHA-256 为 `41c666a7afad3e25f7af9e7c6c2c204724b8b738527a1ef54c5728b0d1d1c9c0`。

## 工作负载与读回

YCSB 的 `workloadseed` 控制每阶段、每个 worker 的随机序列。单前台线程和同一 trial 的种子可复用相同的数据与操作顺序。使用 `measurementtype=hdrhistogram`、`rocksdb.enable_statistics=true`，并将 `-load` 与 `-run` 分开启动。驱动在关闭本进程的数据库后打印 `rocksdb.bytes.written`、`rocksdb.flush.write.bytes` 和 `rocksdb.compact.write.bytes`，阶段结束时另打印原 HdrHistogram 的分操作统计。前台吞吐按 YCSB 的阶段计时口径计算。写入字节三个 ticker 属于 RocksDB，设备落盘字节取自 FEMU。

YCSB 原有的直接写参数为 `rocksdb.use_direct_io_for_flush_compaction`，直接读参数为 `rocksdb.use_direct_reads`。层容量倍率和动态层容量开关分别为 `rocksdb.max_bytes_for_level_multiplier` 和 `rocksdb.level_compaction_dynamic_level_bytes`。若每条记录的值约为 1 KiB，可用 `fieldcount=1`、`fieldlength=1024`；YCSB 序列化还会存入字段名和长度。

`verify create` 在新的 DB 路径写入两轮确定性数据并 flush，通过真实 `CompactFiles` 生成 L1、L2、L3 输出，再调用 `CompactRange`。每层都逐条比较 Get 和有序 Iterator 返回的键值。`verify read` 由独立进程以只读模式重新打开同一数据库，关闭 block cache，并核对全部记录。以下命令在已准备好的隔离实验设备上运行，基线将最后一个参数换为 `snappy`。

```sh
verify create zenfs://dev:DEVICE /verify 2048 1024 none
verify read   zenfs://dev:DEVICE /verify 2048 1024 none
```
