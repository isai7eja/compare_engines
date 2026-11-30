// One small interface for every engine. The timed loop in main.cc is shared;
// engine-specific code lives only in the adapters (*_engine.cc).
#pragma once

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

#include <nlohmann/json.hpp>

namespace bench {

using json = nlohmann::json;

struct EngineError : std::runtime_error {
  using std::runtime_error::runtime_error;
};

struct OpenParams {
  std::string dir;          // engine-private directory inside --data-dir
  bool durable = true;      // commit() must make all prior puts durable
  json options;             // engine-specific block from the config (all keys explicit)
  uint64_t expected_dataset_bytes = 0;  // logical bytes (keys + values) the load writes
};

class Engine {
 public:
  virtual ~Engine() = default;

  virtual void open(const OpenParams& p) = 0;
  virtual void close() = 0;

  // Hot-path calls. Must not print. Errors throw EngineError.
  virtual void put(const char* k, size_t klen, const char* v, size_t vlen) = 0;

  // Point lookup. On hit, copies the full value into `out` (cap bytes) so the
  // value bytes are really touched (important for LMDB, whose mdb_get only
  // returns a pointer into the mmap; without touching it no page fault happens).
  // Returns false on miss. *vlen receives the value length.
  virtual bool get(const char* k, size_t klen, char* out, size_t cap, size_t* vlen) = 0;

  // Range scan of up to n records starting at the first key >= start.
  // Each value is copied into `out` (same reason as get()).
  // Returns the number of records returned; *bytes = sum(key+value) returned.
  virtual size_t scan(const char* start, size_t klen, size_t n, char* out, size_t cap,
                      uint64_t* bytes) = 0;

  // Commit all puts since the previous commit. When durable, this returns only
  // after the data is on stable storage per the engine's sync mechanism.
  virtual void commit() = 0;

  // Engine stats sampled by the stats thread (NOT the worker) every interval.
  // stat_columns() is fixed after open(); sample_stats() fills one value per
  // column. Must be thread-safe w.r.t. the worker. Raw values, no derivation.
  virtual std::vector<std::string> stat_columns() const = 0;
  virtual void sample_stats(std::vector<int64_t>* out) = 0;

  virtual json effective_config() = 0;   // everything the engine really uses
  virtual std::string stats_dump() = 0;  // raw engine text dump
  virtual std::string version() const = 0;

  // Wait for background work (RocksDB flush + compaction). No-op for LMDB.
  // Must return promptly (within ~1 s) once `stop` becomes true, so a
  // SIGTERM from the orchestrator still gets a summary written.
  // Returns a short description of what happened.
  virtual std::string settle(double timeout_s, const std::atomic<bool>& stop) {
    (void)timeout_s;
    (void)stop;
    return "noop";
  }

  // Copy any engine-written config artifacts (e.g. RocksDB OPTIONS file).
  virtual void save_artifacts(const std::string& out_dir) { (void)out_dir; }
};

std::unique_ptr<Engine> make_rocksdb_engine();
std::unique_ptr<Engine> make_lmdb_engine();
std::unique_ptr<Engine> make_null_engine();

// Helper used by adapters: reject unknown/missing option keys so every option
// is explicit in the config (a typo would otherwise silently use a default).
void require_exact_keys(const json& j, const std::vector<std::string>& keys,
                        const std::string& where);

}  // namespace bench
