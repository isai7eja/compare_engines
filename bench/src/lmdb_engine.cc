// LMDB adapter (copy-on-write B+tree). Names verified against LMDB 1.0.3
// lmdb.h and libraries/liblmdb/mdb.c.
//
// Durability mapping (verified in mdb.c: mdb_env_sync0, mdb_env_write_meta,
// MDB_O_META):
//   durable=true  -> no MDB_NOSYNC, no MDB_NOMETASYNC. Each mdb_txn_commit has
//                    two durable points:
//                    1. data pages: MDB_FDATASYNC(me_fd) = fdatasync() on Linux
//                       (fsync() on ext3/ext4 with kernel < 3.6), fcntl(F_FULLFSYNC)
//                       on macOS;
//                    2. meta page: pwrite() to me_mfd, a second fd on the same
//                       file opened O_WRONLY|O_DSYNC, so the write itself is
//                       durable and there is NO second fdatasync on Linux. On
//                       macOS an explicit F_FULLFSYNC follows (O_DSYNC there does
//                       not flush the drive cache).
//   durable=false -> MDB_NOSYNC (commits are not flushed; the OS writes back).
//   MDB_NOMETASYNC is rejected when durable=true: it can lose the last commit
//   on crash, which is weaker than RocksDB's synced WAL.
//
// Page size = OS page size: 16 KiB on Apple Silicon macOS, 4 KiB on x86-64
// Linux. This changes LMDB's write amplification directly; ms_psize is logged.
#include <algorithm>
#include <cstring>
#include <filesystem>
#include <sstream>

#include <unistd.h>

#include <lmdb.h>

#include "engine.h"

namespace fs = std::filesystem;

namespace bench {
namespace {

void check(int rc, const char* what) {
  if (rc != MDB_SUCCESS) throw EngineError(std::string("lmdb ") + what + ": " + mdb_strerror(rc));
}

const std::vector<std::string> kOptionKeys = {
    "map_size_bytes",  // must exceed the dataset (checked)
    "no_readahead",    // MDB_NORDAHEAD: madvise(MADV_RANDOM) on the map
    "write_map",       // MDB_WRITEMAP (default false: writes go through pwrite)
    "no_meta_sync",    // MDB_NOMETASYNC (rejected when durable)
    "max_readers",     // reader-table slots (worker read txn + stats thread need 2)
};

class LmdbEngine final : public Engine {
 public:
  void open(const OpenParams& p) override {
    const json& o = p.options;
    require_exact_keys(o, kOptionKeys, "engine_options.lmdb");
    durable_ = p.durable;
    dir_ = p.dir;
    map_size_ = o.at("map_size_bytes").get<uint64_t>();
    max_readers_ = o.at("max_readers").get<unsigned int>();
    if (max_readers_ < 4) throw EngineError("lmdb.max_readers must be >= 4 (worker + stats thread + headroom)");
    // B+tree pages are partly empty after random inserts (~50-70% fill), so
    // require head-room over the logical dataset.
    if (p.expected_dataset_bytes && map_size_ < p.expected_dataset_bytes * 2)
      throw EngineError("lmdb.map_size_bytes must be >= 2x the logical dataset bytes");

    flags_ = MDB_NOTLS;  // read txns not tied to thread TLS: lets the worker keep a
                         // write txn open and still use its own read txn, and lets
                         // the stats thread take short read txns.
    if (o.at("no_readahead").get<bool>()) flags_ |= MDB_NORDAHEAD;
    if (o.at("write_map").get<bool>()) flags_ |= MDB_WRITEMAP;
    if (o.at("no_meta_sync").get<bool>()) {
      if (durable_) throw EngineError("lmdb.no_meta_sync=true is not durable; refused with durable=true");
      flags_ |= MDB_NOMETASYNC;
    }
    if (!durable_) flags_ |= MDB_NOSYNC;

    fs::create_directories(dir_);
    check(mdb_env_create(&env_), "env_create");
    check(mdb_env_set_mapsize(env_, map_size_), "set_mapsize");
    check(mdb_env_set_maxreaders(env_, max_readers_), "set_maxreaders");
    check(mdb_env_open(env_, dir_.c_str(), flags_, 0644), "env_open");

    MDB_txn* txn = nullptr;
    check(mdb_txn_begin(env_, nullptr, 0, &txn), "txn_begin(dbi)");
    check(mdb_dbi_open(txn, nullptr, 0, &dbi_), "dbi_open");
    check(mdb_txn_commit(txn), "txn_commit(dbi)");

    // Long-lived read txn + cursor: reset after each read and renewed before
    // the next, so reads see the latest committed snapshot with no allocation.
    check(mdb_txn_begin(env_, nullptr, MDB_RDONLY, &rtxn_), "txn_begin(read)");
    check(mdb_cursor_open(rtxn_, dbi_, &cur_), "cursor_open");
    mdb_txn_reset(rtxn_);
  }

  void close() override {
    if (!env_) return;
    if (wtxn_) { mdb_txn_abort(wtxn_); wtxn_ = nullptr; }
    if (cur_) { mdb_cursor_close(cur_); cur_ = nullptr; }
    if (rtxn_) { mdb_txn_abort(rtxn_); rtxn_ = nullptr; }
    mdb_dbi_close(env_, dbi_);
    mdb_env_close(env_);
    env_ = nullptr;
  }

  void put(const char* k, size_t kl, const char* v, size_t vl) override {
    // LMDB has a single writer; all puts between commits share one write txn.
    if (!wtxn_) check(mdb_txn_begin(env_, nullptr, 0, &wtxn_), "txn_begin(write)");
    MDB_val key{kl, const_cast<char*>(k)}, val{vl, const_cast<char*>(v)};
    int rc = mdb_put(wtxn_, dbi_, &key, &val, 0);
    if (rc == MDB_MAP_FULL) throw EngineError("lmdb MDB_MAP_FULL: raise map_size_bytes");
    check(rc, "put");
  }

  bool get(const char* k, size_t kl, char* out, size_t cap, size_t* vl) override {
    check(mdb_txn_renew(rtxn_), "txn_renew");
    MDB_val key{kl, const_cast<char*>(k)}, val{0, nullptr};
    int rc = mdb_get(rtxn_, dbi_, &key, &val);
    bool found = rc == MDB_SUCCESS;
    if (found) {
      *vl = val.mv_size;
      std::memcpy(out, val.mv_data, std::min(cap, val.mv_size));  // fault the pages in
    }
    mdb_txn_reset(rtxn_);
    if (!found && rc != MDB_NOTFOUND) check(rc, "get");
    return found;
  }

  size_t scan(const char* start, size_t kl, size_t n, char* out, size_t cap, uint64_t* bytes) override {
    check(mdb_txn_renew(rtxn_), "txn_renew");
    check(mdb_cursor_renew(rtxn_, cur_), "cursor_renew");
    MDB_val key{kl, const_cast<char*>(start)}, val{0, nullptr};
    size_t got = 0;
    uint64_t b = 0;
    int rc = mdb_cursor_get(cur_, &key, &val, MDB_SET_RANGE);
    while (rc == MDB_SUCCESS && got < n) {
      std::memcpy(out, val.mv_data, std::min(cap, val.mv_size));
      b += key.mv_size + val.mv_size;
      ++got;
      rc = mdb_cursor_get(cur_, &key, &val, MDB_NEXT);
    }
    mdb_txn_reset(rtxn_);
    if (rc != MDB_SUCCESS && rc != MDB_NOTFOUND) check(rc, "scan");
    *bytes = b;
    return got;
  }

  void commit() override {
    if (!wtxn_) return;
    int rc = mdb_txn_commit(wtxn_);  // durable unless MDB_NOSYNC
    wtxn_ = nullptr;
    check(rc, "txn_commit");
  }

  std::vector<std::string> stat_columns() const override {
    return {"lmdb.psize", "lmdb.depth", "lmdb.branch_pages", "lmdb.leaf_pages",
            "lmdb.overflow_pages", "lmdb.entries", "lmdb.last_pgno", "lmdb.last_txnid",
            "lmdb.map_size", "lmdb.num_readers"};
  }

  void sample_stats(std::vector<int64_t>* out) override {
    // Runs on the stats thread. MDB_NOTLS allows this short-lived read txn
    // while the worker holds the write txn.
    out->clear();
    MDB_envinfo info;
    check(mdb_env_info(env_, &info), "env_info");
    MDB_stat st{};
    MDB_txn* txn = nullptr;
    check(mdb_txn_begin(env_, nullptr, MDB_RDONLY, &txn), "txn_begin(stats)");
    int rc = mdb_stat(txn, dbi_, &st);
    mdb_txn_abort(txn);
    check(rc, "stat");
    out->push_back(st.ms_psize);
    out->push_back(st.ms_depth);
    out->push_back(static_cast<int64_t>(st.ms_branch_pages));
    out->push_back(static_cast<int64_t>(st.ms_leaf_pages));
    out->push_back(static_cast<int64_t>(st.ms_overflow_pages));
    out->push_back(static_cast<int64_t>(st.ms_entries));
    out->push_back(static_cast<int64_t>(info.me_last_pgno));
    out->push_back(static_cast<int64_t>(info.me_last_txnid));
    out->push_back(static_cast<int64_t>(info.me_mapsize));
    out->push_back(static_cast<int64_t>(info.me_numreaders));
  }

  json effective_config() override {
    unsigned int f = 0;
    mdb_env_get_flags(env_, &f);
    json j;
    j["env_flags_hex"] = [&] { std::ostringstream s; s << std::hex << f; return s.str(); }();
    j["MDB_NOSYNC"] = (f & MDB_NOSYNC) != 0;
    j["MDB_NOMETASYNC"] = (f & MDB_NOMETASYNC) != 0;
    j["MDB_WRITEMAP"] = (f & MDB_WRITEMAP) != 0;
    j["MDB_NOTLS"] = (f & MDB_NOTLS) != 0;
    j["MDB_NORDAHEAD"] = (f & MDB_NORDAHEAD) != 0;
    j["map_size_bytes"] = map_size_;
    unsigned int mr = 0;
    mdb_env_get_maxreaders(env_, &mr);
    j["max_readers"] = mr;
    j["MDB_NOTLS_reason"] = "always set: worker holds a write txn and its own read txn; stats thread takes short read txns";
    std::vector<int64_t> s;
    sample_stats(&s);
    j["page_size"] = s[0];
    j["os_page_size"] = static_cast<int64_t>(sysconf(_SC_PAGESIZE));
    j["sync_mechanism"] =
#ifdef __APPLE__
        durable_ ? "data pages: fcntl(F_FULLFSYNC); meta page: pwrite on an O_DSYNC fd, then fcntl(F_FULLFSYNC) "
                   "(2 durable points, 2 F_FULLFSYNC per commit)"
                 : "none (MDB_NOSYNC)";
#else
        durable_ ? "data pages: fdatasync() (fsync() on ext3/ext4 with kernel < 3.6); "
                   "meta page: pwrite on an O_DSYNC fd, no second fdatasync (2 durable points per commit)"
                 : "none (MDB_NOSYNC)";
#endif
    j["cache"] = "OS page cache via mmap (no engine-managed cache)";
    j["writer_model"] = "single writer; one write txn per commit group";
    return j;
  }

  std::string stats_dump() override {
    std::vector<std::string> cols = stat_columns();
    std::vector<int64_t> v;
    sample_stats(&v);
    std::ostringstream os;
    os << "### lmdb " << version() << "\n";
    for (size_t i = 0; i < cols.size(); ++i) os << cols[i] << " " << v[i] << "\n";
    os << "### effective_config\n" << effective_config().dump(2) << "\n";
    return os.str();
  }

  std::string version() const override {
    int a, b, c;
    return mdb_version(&a, &b, &c);
  }

 private:
  MDB_env* env_ = nullptr;
  MDB_dbi dbi_ = 0;
  MDB_txn* wtxn_ = nullptr;
  MDB_txn* rtxn_ = nullptr;
  MDB_cursor* cur_ = nullptr;
  unsigned int flags_ = 0;
  uint64_t map_size_ = 0;
  unsigned int max_readers_ = 0;
  bool durable_ = true;
  std::string dir_;
};

}  // namespace

std::unique_ptr<Engine> make_lmdb_engine() { return std::make_unique<LmdbEngine>(); }

}  // namespace bench
