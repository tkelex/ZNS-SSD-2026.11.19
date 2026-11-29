// SST creation and direct-write hints carried through RocksDB's filesystem API.
#pragma once

#include <charconv>
#include <string>
#include "rocksdb/file_system.h"

namespace ROCKSDB_NAMESPACE {
namespace sst_io {

inline constexpr char kNumber[] = "sstlab.file_number";
inline constexpr char kLevel[] = "sstlab.output_level";
inline constexpr char kValidBytes[] = "sstlab.valid_bytes";

inline void SetTable(FileOptions* opts, uint64_t number, int level) {
  if (level >= 0) {
    opts->io_options.property_bag[kNumber] = std::to_string(number);
    opts->io_options.property_bag[kLevel] = std::to_string(level);
  }
}

template <class UInt>
inline bool ParseUnsigned(const std::string& value, UInt* parsed) {
  const char* end = value.data() + value.size();
  const auto result = std::from_chars(value.data(), end, *parsed);
  return result.ec == std::errc{} && result.ptr == end;
}

inline const IOOptions& WithValidLength(const IOOptions& opts, size_t wire,
                                        size_t valid, IOOptions* adjusted) {
  if (wire == valid) return opts;
  *adjusted = opts;
  adjusted->property_bag[kValidBytes] = std::to_string(valid);
  return *adjusted;
}
}  // namespace sst_io
}  // namespace ROCKSDB_NAMESPACE
