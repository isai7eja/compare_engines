// RocksDB adapter. Every option that affects measurements is set explicitly
// from the config (no silent defaults); the full effective options are written
// to metadata and the engine's own OPTIONS file is copied into the run folder.
//
// Names verified against RocksDB 11.13.2 headers (include/rocksdb/options.h,
// advanced_options.h, table.h, statistics.h, db.h) and monitoring/statistics.cc
// for ticker strings. Ticker names are resolved at runtime via TickersNameMap,
// so a renamed ticker fails loudly at open() instead of reporting zeros.
#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <map>
#include <sstream>

#include <rocksdb/cache.h>
#include <rocksdb/convenience.h>
#include <rocksdb/db.h>
#include <rocksdb/filter_policy.h>
#include <rocksdb/options.h>
#include <rocksdb/statistics.h>
#include <rocksdb/table.h>
#include <rocksdb/version.h>
#include <rocksdb/write_batch.h>

#include "engine.h"

namespace fs = std::filesystem;
namespace rdb = ROCKSDB_NAMESPACE;

namespace bench {
namespace {

void check(const rdb::Status& s, const char* what) {
  if (!s.ok()) throw EngineError(std::string("rocksdb ") + what + ": " + s.ToString());
}

// Cumulative tickers sampled every interval. Strings verified in
// monitoring/statistics.cc (RocksDB 11.13.2).
const std::vector<std::string> kTickers = {
    "rocksdb.bytes.written",       // user bytes passed to Write() (keys+values+overhead)
    "rocksdb.wal.bytes",           // bytes written to WAL
    "rocksdb.wal.synced",          // number of WAL syncs
    "rocksdb.flush.write.bytes",   // bytes written by memtable flushes
    "rocksdb.compact.read.bytes",  // bytes read by compaction
    "rocksdb.compact.write.bytes", // bytes written by compaction
    "rocksdb.stall.micros",        // cumulative write-stall time (us)
    // TODO(verify): whether integrated BlobDB (enable_blob_files) increments
    // this ticker for both flush- and compaction-written blob bytes. Cross-check
    // against the device counters and the per-level "Wblob" column in the
    // rocksdb.stats dump.
    "rocksdb.blobdb.blob.file.bytes.written",
    "rocksdb.bytes.read",
    "rocksdb.block.cache.hit",
    "rocksdb.block.cache.miss",
    "rocksdb.bloom.filter.useful",
};

// Integer properties (gauges unless noted). Constants verified in db.h.
std::vector<std::pair<std::string, std::string>> int_props() {
  using P = rdb::DB::Properties;
  return {
      {"rocksdb.estimate-pending-compaction-bytes", P::kEstimatePendingCompactionBytes},
      {"rocksdb.num-running-compactions", P::kNumRunningCompactions},
      {"rocksdb.num-running-flushes", P::kNumRunningFlushes},
      {"rocksdb.compaction-pending", P::kCompactionPending},
      {"rocksdb.is-write-stopped", P::kIsWriteStopped},
      {"rocksdb.actual-delayed-write-rate", P::kActualDelayedWriteRate},
      {"rocksdb.cur-size-all-mem-tables", P::kCurSizeAllMemTables},
      {"rocksdb.num-immutable-mem-table", P::kNumImmutableMemTable},
      {"rocksdb.live-sst-files-size", P::kLiveSstFilesSize},
      {"rocksdb.total-sst-files-size", P::kTotalSstFilesSize},
      {"rocksdb.live-blob-file-size", P::kLiveBlobFileSize},
      {"rocksdb.total-blob-file-size", P::kTotalBlobFileSize},
      {"rocksdb.block-cache-usage", P::kBlockCacheUsage},
      {"rocksdb.estimate-num-keys", P::kEstimateNumKeys},
  };
}

const std::vector<std::string> kOptionKeys = {
    "compaction_style",            // "leveled" | "universal"
    "enable_blob_files", "min_blob_size", "blob_file_size",
    "enable_blob_garbage_collection", "blob_garbage_collection_age_cutoff",
    "write_buffer_size", "max_write_buffer_number", "min_write_buffer_number_to_merge",
    "max_background_jobs",
    "level0_file_num_compaction_trigger", "max_bytes_for_level_base",
    "target_file_size_base", "level_compaction_dynamic_level_bytes",
    "block_cache_bytes", "bloom_bits_per_key", "block_size",
    "cache_index_and_filter_blocks",
    "use_direct_reads", "use_direct_io_for_flush_and_compaction",
    "advise_random_on_open", "bytes_per_sync", "wal_bytes_per_sync",
    "use_fsync", "max_open_files",
    "write_mode",                  // "write_batch" | "per_op"
};

class RocksEngine final : public Engine {
 public:
  void open(const OpenParams& p) override {
    const json& o = p.options;
    require_exact_keys(o, kOptionKeys, "engine_options.rocksdb");
    durable_ = p.durable;
    dir_ = p.dir;

    write_mode_ = o.at("write_mode").get<std::string>();
    if (write_mode_ != "write_batch" && write_mode_ != "per_op")
      throw EngineError("rocksdb.write_mode must be write_batch or per_op");

    rdb::Options opt;
    opt.create_if_missing = true;

    const std::string cs = o.at("compaction_style").get<std::string>();
    if (cs == "leveled") opt.compaction_style = rdb::kCompactionStyleLevel;
    else if (cs == "universal") opt.compaction_style = rdb::kCompactionStyleUniversal;
    else throw EngineError("rocksdb.compaction_style must be leveled or universal");

    // Compression OFF everywhere (LMDB has none). bottommost_compression's
    // default is kDisableCompressionOption ("use `compression`"); set it
    // explicitly anyway so the effective options show kNoCompression.
    opt.compression = rdb::kNoCompression;
    opt.bottommost_compression = rdb::kNoCompression;
    opt.compression_per_level.clear();
    opt.blob_compression_type = rdb::kNoCompression;

    opt.enable_blob_files = o.at("enable_blob_files").get<bool>();
    opt.min_blob_size = o.at("min_blob_size").get<uint64_t>();
    opt.blob_file_size = o.at("blob_file_size").get<uint64_t>();
    opt.enable_blob_garbage_collection = o.at("enable_blob_garbage_collection").get<bool>();
    opt.blob_garbage_collection_age_cutoff = o.at("blob_garbage_collection_age_cutoff").get<double>();

    opt.write_buffer_size = o.at("write_buffer_size").get<size_t>();
    opt.max_write_buffer_number = o.at("max_write_buffer_number").get<int>();
    opt.min_write_buffer_number_to_merge = o.at("min_write_buffer_number_to_merge").get<int>();
    opt.max_background_jobs = o.at("max_background_jobs").get<int>();
    opt.level0_file_num_compaction_trigger = o.at("level0_file_num_compaction_trigger").get<int>();
    opt.max_bytes_for_level_base = o.at("max_bytes_for_level_base").get<uint64_t>();
    opt.target_file_size_base = o.at("target_file_size_base").get<uint64_t>();
    opt.level_compaction_dynamic_level_bytes = o.at("level_compaction_dynamic_level_bytes").get<bool>();

    // Direct I/O off by default: with buffered I/O RocksDB data is cached both
    // in the block cache and in the OS page cache. LMDB uses only the page
    // cache. Neither choice equalizes cache budgets; record whichever is used.
    opt.use_direct_reads = o.at("use_direct_reads").get<bool>();
    opt.use_direct_io_for_flush_and_compaction = o.at("use_direct_io_for_flush_and_compaction").get<bool>();
    // Readahead parity with LMDB's MDB_NORDAHEAD (madvise MADV_RANDOM).
    // TODO(verify): on macOS posix_fadvise does not exist; whether RocksDB's
    // Fadvise is a no-op there has not been confirmed in env/io_posix.cc.
    opt.advise_random_on_open = o.at("advise_random_on_open").get<bool>();
    opt.bytes_per_sync = o.at("bytes_per_sync").get<uint64_t>();
    opt.wal_bytes_per_sync = o.at("wal_bytes_per_sync").get<uint64_t>();
    // use_fsync=false -> PosixWritableFile::Sync -> fdatasync on Linux,
    // fcntl(F_FULLFSYNC) on macOS (HAVE_FULLFSYNC; verified in io_posix.cc and
    // in the Homebrew dylib's strings). use_fsync=true -> fsync / F_FULLFSYNC.
    opt.use_fsync = o.at("use_fsync").get<bool>();
    opt.max_open_files = o.at("max_open_files").get<int>();

    rdb::BlockBasedTableOptions t;
    t.block_size = o.at("block_size").get<size_t>();
    t.block_cache = rdb::NewLRUCache(o.at("block_cache_bytes").get<size_t>());
    const double bits = o.at("bloom_bits_per_key").get<double>();
    if (bits > 0) t.filter_policy.reset(rdb::NewBloomFilterPolicy(bits));
    t.cache_index_and_filter_blocks = o.at("cache_index_and_filter_blocks").get<bool>();
    opt.table_factory.reset(rdb::NewBlockBasedTableFactory(t));

    stats_ = rdb::CreateDBStatistics();
    opt.statistics = stats_;

    // Never let RocksDB write its periodic stats dump on its own schedule into
    // LOG during the run (adds unplanned writes). 0 = disabled.
    opt.stats_dump_period_sec = 0;
    opt.stats_persist_period_sec = 0;

    fs::create_directories(dir_);
    check(rdb::DB::Open(opt, dir_, &db_), "open");  // RocksDB 11: unique_ptr overload
    opts_ = opt;

    // Write options. The WAL is always enabled; sync only when durable.
    wo_commit_.sync = durable_;
    wo_commit_.disableWAL = false;
    wo_nosync_.sync = false;
    wo_nosync_.disableWAL = false;

    // Resolve tickers once (fails loudly if a name doesn't exist).
    std::map<std::string, uint32_t> by_name;
    for (const auto& [tk, name] : rdb::TickersNameMap) by_name[name] = tk;
    for (const auto& n : kTickers) {
      auto it = by_name.find(n);
      if (it == by_name.end()) throw EngineError("ticker not found in TickersNameMap: " + n);
      ticker_ids_.push_back(it->second);
    }
    props_ = int_props();
    num_levels_ = db_->NumberLevels();
    for (int i = 0; i < num_levels_; ++i)
      level_props_.push_back(rdb::DB::Properties::kNumFilesAtLevelPrefix + std::to_string(i));
  }

  void close() override {
    if (db_) {
      check(db_->Close(), "close");
      db_.reset();
    }
  }

  void put(const char* k, size_t kl, const char* v, size_t vl) override {
    if (write_mode_ == "write_batch") {
      // Buffered in a WriteBatch; nothing reaches the engine until commit(),
      // which mirrors one LMDB write transaction per N ops.
      check(batch_.Put(rdb::Slice(k, kl), rdb::Slice(v, vl)), "batch put");
    } else {
      // per_op: each op goes through memtable + WAL write (no sync); commit()
      // then calls SyncWAL(). Durable after commit, but visible earlier.
      check(db_->Put(wo_nosync_, rdb::Slice(k, kl), rdb::Slice(v, vl)), "put");
    }
  }

  bool get(const char* k, size_t kl, char* out, size_t cap, size_t* vl) override {
    pin_.Reset();  // reuse the PinnableSlice; avoids allocating a std::string per op
    rdb::Status s = db_->Get(ro_, db_->DefaultColumnFamily(), rdb::Slice(k, kl), &pin_);
    if (s.IsNotFound()) return false;
    check(s, "get");
    *vl = pin_.size();
    std::memcpy(out, pin_.data(), std::min(cap, pin_.size()));  // touch value bytes
    pin_.Reset();
    return true;
  }

  size_t scan(const char* start, size_t kl, size_t n, char* out, size_t cap, uint64_t* bytes) override {
    // A new iterator per scan is how applications use RocksDB; its internal
    // allocation is part of the engine's cost (LMDB renews a cursor instead).
    std::unique_ptr<rdb::Iterator> it(db_->NewIterator(ro_));
    size_t got = 0;
    uint64_t b = 0;
    for (it->Seek(rdb::Slice(start, kl)); it->Valid() && got < n; it->Next()) {
      rdb::Slice v = it->value();
      std::memcpy(out, v.data(), std::min(cap, v.size()));  // touch value bytes
      b += it->key().size() + v.size();
      ++got;
    }
    check(it->status(), "scan");
    *bytes = b;
    return got;
  }

  void commit() override {
    if (write_mode_ == "write_batch") {
      if (batch_.Count() == 0) return;
      check(db_->Write(wo_commit_, &batch_), "write batch");
      batch_.Clear();  // keeps the rep_ capacity: no realloc next batch
    } else if (durable_) {
      check(db_->SyncWAL(), "SyncWAL");
    }
  }

  std::vector<std::string> stat_columns() const override {
    std::vector<std::string> c = kTickers;
    for (const auto& p : props_) c.push_back(p.first);
    for (int i = 0; i < num_levels_; ++i) c.push_back("rocksdb.num-files-at-level" + std::to_string(i));
    return c;
  }

  void sample_stats(std::vector<int64_t>* out) override {
    out->clear();
    for (uint32_t id : ticker_ids_) out->push_back(static_cast<int64_t>(stats_->getTickerCount(id)));
    for (const auto& p : props_) {
      uint64_t v = 0;
      out->push_back(db_->GetIntProperty(p.second, &v) ? static_cast<int64_t>(v) : -1);
    }
    for (const auto& lp : level_props_) {
      std::string s;
      out->push_back(db_->GetProperty(lp, &s) ? std::stoll(s) : -1);
    }
  }

  json effective_config() override {
    json j;
    std::string dbo, cfo;
    rdb::ConfigOptions co;
    check(rdb::GetStringFromDBOptions(co, rdb::DBOptions(opts_), &dbo), "GetStringFromDBOptions");
    check(rdb::GetStringFromColumnFamilyOptions(co, rdb::ColumnFamilyOptions(opts_), &cfo),
          "GetStringFromColumnFamilyOptions");
    j["db_options"] = dbo;
    j["cf_options"] = cfo;
    j["table_factory_options"] = opts_.table_factory->GetPrintableOptions();
    j["write_mode"] = write_mode_;
    j["commit_write_options_sync"] = wo_commit_.sync;
    j["wal_enabled"] = !wo_commit_.disableWAL;
    j["sync_mechanism"] =
#ifdef __APPLE__
        opts_.use_fsync ? "fcntl(F_FULLFSYNC) via PosixWritableFile::Fsync (HAVE_FULLFSYNC)"
                        : "fcntl(F_FULLFSYNC) via PosixWritableFile::Sync (HAVE_FULLFSYNC)";
#else
        opts_.use_fsync ? "fsync() via PosixWritableFile::Fsync" : "fdatasync() via PosixWritableFile::Sync";
#endif
    j["statistics_level"] = static_cast<int>(stats_->get_stats_level());
    j["num_levels"] = num_levels_;
    return j;
  }

  std::string stats_dump() override {
    std::ostringstream os;
    std::string s;
    os << "### rocksdb.stats\n";
    if (db_->GetProperty(rdb::DB::Properties::kStats, &s)) os << s << "\n";
    os << "### rocksdb.levelstats\n";
    if (db_->GetProperty(rdb::DB::Properties::kLevelStats, &s)) os << s << "\n";
    os << "### statistics (all tickers and histograms)\n" << stats_->ToString() << "\n";
    return os.str();
  }

  std::string version() const override { return rdb::GetRocksVersionAsString(true); }

  std::string settle(double timeout_s, const std::atomic<bool>& stop) override {
    // WaitForCompact in 1 s slices (Status::TimedOut per slice, verified in
    // options.h) so a stop request is honoured within ~1 s. A single long
    // wait would ignore SIGTERM and get the run SIGKILLed with no summary.
    rdb::WaitForCompactOptions w;
    w.flush = true;  // flush memtables first so the tree is in its final shape
    w.timeout = std::chrono::microseconds(1000000);
    const auto deadline = std::chrono::steady_clock::now() +
                          std::chrono::microseconds(static_cast<int64_t>(timeout_s * 1e6));
    for (int slices = 1;; ++slices) {
      rdb::Status s = db_->WaitForCompact(w);
      if (s.ok()) return "WaitForCompact ok after " + std::to_string(slices) + " slice(s)";
      if (!s.IsTimedOut()) return "WaitForCompact: " + s.ToString();
      if (stop.load()) return "interrupted by stop request";
      if (std::chrono::steady_clock::now() >= deadline) return "timed out after " + std::to_string(timeout_s) + " s";
    }
  }

  void save_artifacts(const std::string& out_dir) override {
    // RocksDB persists the authoritative effective options as OPTIONS-<n>.
    fs::path newest;
    for (const auto& e : fs::directory_iterator(dir_)) {
      auto name = e.path().filename().string();
      if (name.rfind("OPTIONS-", 0) == 0 && (newest.empty() || name > newest.filename().string()))
        newest = e.path();
    }
    if (!newest.empty())
      fs::copy_file(newest, fs::path(out_dir) / "rocksdb_OPTIONS.ini", fs::copy_options::overwrite_existing);
    if (fs::exists(fs::path(dir_) / "LOG"))
      fs::copy_file(fs::path(dir_) / "LOG", fs::path(out_dir) / "rocksdb_LOG.txt",
                    fs::copy_options::overwrite_existing);
  }

 private:
  std::unique_ptr<rdb::DB> db_;
  rdb::Options opts_;
  std::shared_ptr<rdb::Statistics> stats_;
  rdb::WriteOptions wo_commit_, wo_nosync_;
  rdb::ReadOptions ro_;
  rdb::WriteBatch batch_;
  rdb::PinnableSlice pin_;
  std::string write_mode_;
  std::string dir_;
  bool durable_ = true;
  std::vector<uint32_t> ticker_ids_;
  std::vector<std::pair<std::string, std::string>> props_;
  std::vector<std::string> level_props_;
  int num_levels_ = 0;
};

}  // namespace

std::unique_ptr<Engine> make_rocksdb_engine() { return std::make_unique<RocksEngine>(); }

}  // namespace bench
