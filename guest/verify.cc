// Run create and read as separate processes so DB::Get crosses a cold cache.
#include <cstdint>
#include <cstdio>
#include <exception>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

#include "rocksdb/db.h"
#include "rocksdb/env.h"
#include "rocksdb/metadata.h"
#include "rocksdb/table.h"
#include "rocksdb/utilities/options_util.h"

namespace {
namespace r = ROCKSDB_NAMESPACE;

void Check(const r::Status& s) {
  if (!s.ok()) throw std::runtime_error(s.ToString());
}

std::string Key(uint32_t row) {
  char key[32];
  std::snprintf(key, sizeof(key), "check-%010u", row);
  return key;
}

std::string Value(uint32_t row, unsigned pass, size_t bytes) {
  // The bytes vary by row and version. A repeated 128-byte motif also gives
  // each actual encoder a nontrivial compressible input.
  uint32_t state = (row + 1) * 2654435761U ^ ((pass + 1) * 2246822519U);
  unsigned char motif[128];
  for (auto& c : motif) {
    state ^= state << 13;
    state ^= state >> 17;
    state ^= state << 5;
    c = static_cast<unsigned char>(state);
  }
  std::string value(bytes, '\0');
  for (size_t i = 0; i < bytes; ++i) value[i] = static_cast<char>(motif[i % 128]);
  return value;
}

void ReadAll(r::DB* db, uint32_t rows, size_t bytes, unsigned pass) {
  r::ReadOptions ro;
  ro.fill_cache = false;
  ro.verify_checksums = true;
  for (uint32_t i = 0; i < rows; ++i) {
    const std::string key = Key(i);
    std::string read;
    Check(db->Get(ro, key, &read));
    if (read != Value(i, pass, bytes)) throw std::runtime_error("Value mismatch for " + key);
  }
  std::unique_ptr<r::Iterator> it(db->NewIterator(ro));
  uint32_t count = 0;
  for (it->SeekToFirst(); it->Valid(); it->Next()) {
    if (count >= rows || it->key() != Key(count) || it->value() != Value(count, pass, bytes))
      throw std::runtime_error("Iterator mismatch at row " + std::to_string(count));
    ++count;
  }
  Check(it->status());
  if (count != rows) throw std::runtime_error("Iterator row count mismatch");
}

void PrintLive(r::DB* db, unsigned stage) {
  std::vector<r::LiveFileMetaData> files;
  db->GetLiveFilesMetaData(&files);
  for (const auto& f : files) {
    std::cout << "SST_LIVE stage=" << stage << " number=" << f.file_number
              << " level=" << f.level << " size=" << f.size << '\n';
  }
}

void Create(r::DB* db, uint32_t rows, size_t bytes, r::CompressionType codec) {
  for (unsigned pass = 0; pass < 2; ++pass) {
    for (uint32_t i = 0; i < rows; ++i) {
      Check(db->Put(r::WriteOptions(), Key(i), Value(i, pass, bytes)));
    }
    Check(db->Flush(r::FlushOptions()));
  }
  PrintLive(db, 0);
  for (int level = 1; level <= 3; ++level) {
    std::vector<r::LiveFileMetaData> files;
    db->GetLiveFilesMetaData(&files);
    std::vector<std::string> inputs;
    for (const auto& f : files) inputs.push_back(f.relative_filename);
    r::CompactionOptions compact;
    compact.compression = codec;
    compact.output_file_size_limit = 512 * 1024;
    Check(db->CompactFiles(compact, inputs, level));
    files.clear();
    db->GetLiveFilesMetaData(&files);
    if (files.empty()) throw std::runtime_error("No SST files after compaction");
    for (const auto& f : files) {
      if (f.level != level) throw std::runtime_error("Unexpected SST output level");
    }
    PrintLive(db, static_cast<unsigned>(level));
    ReadAll(db, rows, bytes, 1);
  }
  r::CompactRangeOptions range;
  range.bottommost_level_compaction = r::BottommostLevelCompaction::kForce;
  Check(db->CompactRange(range, nullptr, nullptr));
  PrintLive(db, 4);
}
}  // namespace

int main(int argc, char** argv) {
  if (argc != 7) {
    std::cerr << "usage: verify create|read FS_URI|posix DB_PATH ROWS VALUE_BYTES none|snappy\n";
    return 2;
  }
  try {
    std::string phase(argv[1]), uri(argv[2]), codec(argv[6]);
    if ((phase != "create" && phase != "read") || (codec != "none" && codec != "snappy"))
      throw std::runtime_error("Unknown phase or codec");
    const uint64_t requested_rows = std::stoull(argv[4]);
    const uint64_t bytes = std::stoull(argv[5]);
    if (!requested_rows || requested_rows > UINT32_MAX || !bytes || bytes > 16384)
      throw std::runtime_error("Invalid row count or value size (1..16384)");
    const uint32_t rows = static_cast<uint32_t>(requested_rows);
    r::Options opt;
    std::shared_ptr<r::Env> env_guard;
    if (uri != "posix") {
      r::Env* env = nullptr;
      Check(r::Env::CreateFromUri(r::ConfigOptions(), "", uri, &env, &env_guard));
      opt.env = env;
    }
    opt.create_if_missing = phase == "create";
    opt.error_if_exists = phase == "create";
    opt.disable_auto_compactions = true;
    opt.level_compaction_dynamic_level_bytes = false;
    opt.compression = codec == "none" ? r::kNoCompression : r::kSnappyCompression;
    opt.use_direct_reads = true;
    opt.use_direct_io_for_flush_and_compaction = true;
    opt.write_buffer_size = 2 * 1024 * 1024;
    opt.target_file_size_base = 512 * 1024;
    opt.max_background_jobs = 2;
    r::BlockBasedTableOptions table;
    table.no_block_cache = true;
    opt.table_factory.reset(r::NewBlockBasedTableFactory(table));
    r::DB* raw = nullptr;
    Check(phase == "create" ? r::DB::Open(opt, argv[3], &raw)
                            : r::DB::OpenForReadOnly(opt, argv[3], &raw));
    std::unique_ptr<r::DB> db(raw);
    if (phase == "create") Create(db.get(), rows, bytes, opt.compression);
    ReadAll(db.get(), rows, bytes, 1);
    Check(db->Close());
    std::cout << "VERIFY_OK phase=" << phase << " rows=" << rows
              << " value_bytes=" << bytes << " checked=get+iterator\n";
  } catch (const std::exception& error) {
    std::cerr << "VERIFY_FAILED " << error.what() << '\n';
    return 1;
  }
}
