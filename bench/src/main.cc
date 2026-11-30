// bench: single-process storage-engine benchmark harness.
//
//   ./bench --engine rocksdb|lmdb|null --config config.json --data-dir DIR --out DIR
//
// Design (see README.md for the full rationale):
//   * One worker thread (main) runs the timed loop for every engine through
//     the Engine interface. Keys/values are pre-generated in chunks outside the
//     per-op timer; inside the timer there is only the engine call (and the
//     commit, when this op closes a commit group).
//   * A stats thread wakes every interval_ms, swaps HdrHistogram interval
//     recorders (lock-free for the worker), reads atomic counters and engine
//     stats, and appends one row to each CSV. The worker never prints or does
//     file I/O.
//   * All counters in CSVs are raw cumulative values; per-interval latency
//     percentiles are the only interval-local values (inherently so).
//   * The harness never deletes anything. Wiping the data dir is the
//     orchestrator's job; the harness refuses to load into a non-empty dir.
#include <algorithm>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <mutex>
#include <new>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

#include <sys/utsname.h>
#ifdef __APPLE__
#include <libproc.h>
#include <sys/resource.h>
#endif
#include <unistd.h>

#include <hdr/hdr_histogram.h>
#include <hdr/hdr_histogram_version.h>
#include <hdr/hdr_interval_recorder.h>
#include <lmdb.h>
#include <rocksdb/version.h>

#include "engine.h"
#include "keygen.h"

namespace fs = std::filesystem;
using bench::json;
using SteadyClock = std::chrono::steady_clock;

// ---------------------------------------------------------------------------
// Allocation counter for the timed region (acceptance test: no allocation in
// the timed loop). The flag is thread-local and set only around the engine
// call, so it counts allocations made inside the timed region on the worker.
// With the null engine any non-zero count is a harness bug. With real engines
// it also includes engine-internal allocations (e.g. RocksDB's per-scan
// iterator) when the dynamic linker routes them to this operator new.
// ---------------------------------------------------------------------------
static std::atomic<uint64_t> g_timed_allocs{0};
static thread_local bool t_in_timed = false;

void* operator new(std::size_t n) {
  if (t_in_timed) g_timed_allocs.fetch_add(1, std::memory_order_relaxed);
  if (void* p = std::malloc(n ? n : 1)) return p;
  throw std::bad_alloc();
}
void* operator new[](std::size_t n) { return ::operator new(n); }
void operator delete(void* p) noexcept { std::free(p); }
void operator delete[](void* p) noexcept { std::free(p); }
void operator delete(void* p, std::size_t) noexcept { std::free(p); }
void operator delete[](void* p, std::size_t) noexcept { std::free(p); }
// Aligned forms (C++17): without these, over-aligned allocations bypass the
// counter. posix_memalign memory is released with free(), so the aligned
// deletes can share free() with the plain ones.
void* operator new(std::size_t n, std::align_val_t al) {
  if (t_in_timed) g_timed_allocs.fetch_add(1, std::memory_order_relaxed);
  std::size_t a = std::max(static_cast<std::size_t>(al), sizeof(void*));
  void* p = nullptr;
  if (posix_memalign(&p, a, n ? n : 1) != 0) throw std::bad_alloc();
  return p;
}
void* operator new[](std::size_t n, std::align_val_t al) { return ::operator new(n, al); }
void operator delete(void* p, std::align_val_t) noexcept { std::free(p); }
void operator delete[](void* p, std::align_val_t) noexcept { std::free(p); }
void operator delete(void* p, std::size_t, std::align_val_t) noexcept { std::free(p); }
void operator delete[](void* p, std::size_t, std::align_val_t) noexcept { std::free(p); }

namespace bench {
namespace {

std::atomic<bool> g_stop_requested{false};
extern "C" void on_signal(int) { g_stop_requested.store(true); }

int64_t epoch_ms() {
  return std::chrono::duration_cast<std::chrono::milliseconds>(
             std::chrono::system_clock::now().time_since_epoch())
      .count();
}
int64_t mono_ns() {
  return std::chrono::duration_cast<std::chrono::nanoseconds>(SteadyClock::now().time_since_epoch()).count();
}

[[noreturn]] void die(const std::string& msg) {
  std::cerr << "bench: error: " << msg << std::endl;
  std::exit(2);
}

// ---------------------------------------------------------------------------
// Build info (printed into every summary and available via --print-build-info)
// ---------------------------------------------------------------------------
json build_info() {
  json j;
  j["build_type"] = BENCH_BUILD_TYPE;
  j["cxx_flags"] = BENCH_CXX_FLAGS;
  j["compiler"] = BENCH_COMPILER_ID;
  j["compiler_version_macro"] = __VERSION__;
#ifdef NDEBUG
  j["ndebug"] = true;
#else
  j["ndebug"] = false;
#endif
  j["rocksdb_compile_version"] = std::to_string(ROCKSDB_MAJOR) + "." + std::to_string(ROCKSDB_MINOR) + "." +
                                 std::to_string(ROCKSDB_PATCH);
  j["rocksdb_runtime_version"] = ROCKSDB_NAMESPACE::GetRocksVersionAsString(true);
  json props = json::object();
  for (const auto& [k, v] : ROCKSDB_NAMESPACE::GetRocksBuildProperties()) props[k] = v;
  j["rocksdb_build_properties"] = props;
  j["rocksdb_link_target"] = BENCH_ROCKSDB_TARGET;
  j["lmdb_compile_version"] = MDB_VERSION_STRING;
  int a, b, c;
  j["lmdb_runtime_version"] = mdb_version(&a, &b, &c);
  j["lmdb_library"] = BENCH_LMDB_LIBRARY;
  j["hdr_histogram_version"] = HDR_HISTOGRAM_VERSION;
  j["nlohmann_json_version"] = std::to_string(NLOHMANN_JSON_VERSION_MAJOR) + "." +
                               std::to_string(NLOHMANN_JSON_VERSION_MINOR) + "." +
                               std::to_string(NLOHMANN_JSON_VERSION_PATCH);
  struct utsname u;
  if (uname(&u) == 0) j["uname"] = std::string(u.sysname) + " " + u.release + " " + u.machine;
  j["steady_clock_period_ns"] = 1e9 * SteadyClock::period::num / SteadyClock::period::den;
  return j;
}

// ---------------------------------------------------------------------------
// Config
// ---------------------------------------------------------------------------
enum class Workload { Load, Update, ReadPoint, ReadRange, Mixed };

struct PhaseSpec {
  Workload w;
  std::string workload_str;
  std::string name;          // unique, used in file names
  uint64_t ops = 0;          // 0 = unbounded (then duration_s must be set)
  double duration_s = 0;     // 0 = unbounded
  double missing_ratio = 0;  // read-point
  uint64_t range_len = 0;    // read-range
  double read_ratio = 0;     // mixed: fraction of ops that are reads
  bool settle_before = false;
  double settle_timeout_s = 0;
  json raw;
};

struct Config {
  size_t value_size = 0, key_size = 0;
  uint64_t num_records = 0;
  bool sequential = false;
  uint64_t seed = 0;
  int threads = 1;
  uint64_t sync_every_n_ops = 0;
  bool durable = true;
  int interval_ms = 1000;
  std::vector<PhaseSpec> phases;
  json engine_options;
  json raw;
};

template <class T>
T req(const json& j, const char* k, const std::string& where) {
  if (!j.contains(k)) die(where + ": missing required field '" + k + "'");
  try {
    return j.at(k).get<T>();
  } catch (const std::exception& e) {
    die(where + ": bad value for '" + k + "': " + e.what());
  }
}

Config parse_config(const json& j) {
  const std::vector<std::string> top = {"value_size", "key_size", "num_records", "dataset_bytes", "key_pattern",
                                        "seed", "threads", "sync_every_n_ops", "durable", "interval_ms",
                                        "phases", "engine_options", "comment"};
  for (auto it = j.begin(); it != j.end(); ++it)
    if (std::find(top.begin(), top.end(), it.key()) == top.end()) die("config: unknown field '" + it.key() + "'");

  Config c;
  c.raw = j;
  c.value_size = req<size_t>(j, "value_size", "config");
  c.key_size = req<size_t>(j, "key_size", "config");
  if (c.key_size < 8) die("config: key_size must be >= 8 (8-byte big-endian id prefix)");
  if (c.value_size == 0 || c.value_size > (64u << 20)) die("config: value_size out of range");
  const bool has_n = j.contains("num_records"), has_b = j.contains("dataset_bytes");
  if (has_n == has_b) die("config: set exactly one of num_records or dataset_bytes");
  c.num_records = has_n ? req<uint64_t>(j, "num_records", "config")
                        : req<uint64_t>(j, "dataset_bytes", "config") / (c.key_size + c.value_size);
  if (c.num_records < 2) die("config: dataset too small");
  const auto kp = req<std::string>(j, "key_pattern", "config");
  if (kp != "random" && kp != "sequential") die("config: key_pattern must be random or sequential");
  c.sequential = kp == "sequential";
  c.seed = req<uint64_t>(j, "seed", "config");
  c.threads = req<int>(j, "threads", "config");
  // Single worker only: LMDB is single-writer, and multi-threaded readers
  // would need per-thread read txns and histograms. Not implemented yet.
  if (c.threads != 1) die("config: only threads=1 is implemented");
  c.sync_every_n_ops = req<uint64_t>(j, "sync_every_n_ops", "config");
  if (c.sync_every_n_ops < 1) die("config: sync_every_n_ops must be >= 1 (commit group size)");
  c.durable = req<bool>(j, "durable", "config");
  c.interval_ms = req<int>(j, "interval_ms", "config");
  if (c.interval_ms < 10) die("config: interval_ms must be >= 10");
  c.engine_options = req<json>(j, "engine_options", "config");

  const json& ph = j.at("phases");
  if (!ph.is_array() || ph.empty()) die("config: phases must be a non-empty array");
  std::vector<std::string> names;
  for (size_t i = 0; i < ph.size(); ++i) {
    const json& p = ph[i];
    const std::string where = "phases[" + std::to_string(i) + "]";
    PhaseSpec s;
    s.raw = p;
    s.workload_str = req<std::string>(p, "workload", where);
    const std::vector<std::string> allowed = {"workload", "ops", "duration_s", "missing_ratio", "range_scan_len",
                                              "read_write_ratio", "settle_before", "settle_timeout_s", "name"};
    for (auto it = p.begin(); it != p.end(); ++it)
      if (std::find(allowed.begin(), allowed.end(), it.key()) == allowed.end())
        die(where + ": unknown field '" + it.key() + "'");
    if (s.workload_str == "load") s.w = Workload::Load;
    else if (s.workload_str == "update") s.w = Workload::Update;
    else if (s.workload_str == "read-point") s.w = Workload::ReadPoint;
    else if (s.workload_str == "read-range") s.w = Workload::ReadRange;
    else if (s.workload_str == "mixed") s.w = Workload::Mixed;
    else die(where + ": unknown workload '" + s.workload_str + "'");

    s.ops = p.value("ops", uint64_t{0});
    s.duration_s = p.value("duration_s", 0.0);
    s.settle_before = p.value("settle_before", false);
    s.settle_timeout_s = p.value("settle_timeout_s", 3600.0);
    if (s.w == Workload::Load) {
      if (s.ops || s.duration_s) die(where + ": load always writes num_records; do not set ops/duration_s");
      if (i != 0) die(where + ": load must be the first phase");
      s.ops = c.num_records;
    } else if (s.w == Workload::Update) {
      if (!s.ops && !s.duration_s) s.ops = c.num_records;  // one full overwrite pass
    } else if (!s.ops && !s.duration_s) {
      die(where + ": set ops and/or duration_s");
    }
    if (s.w == Workload::ReadPoint) {
      s.missing_ratio = req<double>(p, "missing_ratio", where);
      if (s.missing_ratio < 0 || s.missing_ratio > 1) die(where + ": missing_ratio in [0,1]");
    }
    if (s.w == Workload::ReadRange) {
      s.range_len = req<uint64_t>(p, "range_scan_len", where);
      if (s.range_len < 1 || s.range_len >= c.num_records) die(where + ": range_scan_len must be in [1, num_records)");
    }
    if (s.w == Workload::Mixed) {
      s.read_ratio = req<double>(p, "read_write_ratio", where);
      if (s.read_ratio < 0 || s.read_ratio > 1) die(where + ": read_write_ratio (fraction of reads) in [0,1]");
    }
    std::string base = p.value("name", s.workload_str + (s.w == Workload::ReadRange ? "-" + std::to_string(s.range_len) : ""));
    std::string nm = base;
    for (int k = 2; std::find(names.begin(), names.end(), nm) != names.end(); ++k) nm = base + "-" + std::to_string(k);
    names.push_back(nm);
    s.name = nm;
    c.phases.push_back(s);
  }
  return c;
}

// ---------------------------------------------------------------------------
// Op stream. Ops are generated in fixed-size chunks; buffers are allocated once.
// ---------------------------------------------------------------------------
enum OpType : uint8_t { kPut = 0, kGet = 1, kScan = 2 };

struct Chunk {
  static constexpr size_t kCap = 4096;
  size_t n = 0;
  std::vector<char> keys;
  std::vector<uint32_t> voff;
  std::vector<uint8_t> type;
  std::vector<uint8_t> expect_found;
  explicit Chunk(size_t key_size) : keys(kCap * key_size), voff(kCap), type(kCap), expect_found(kCap) {}
};

class OpStream {
 public:
  OpStream(const Config& c, const PhaseSpec& p, size_t phase_index, const ValuePool& pool)
      : c_(c), p_(p), pool_(pool), phase_index_(phase_index) {
    // Per-phase seeds derived from the run seed and the phase index, so the
    // stream for phase k is identical across engines.
    rng_ = mix64(c.seed ^ (0x51ED2700ULL + phase_index * 0x1000193ULL));
    load_perm_ = Permutation(c.num_records, mix64(c.seed ^ 0x10AD));
    update_perm_ = Permutation(c.num_records, mix64(c.seed ^ 0x0BDA7E ^ phase_index));
  }

  // Fill the next chunk. Returns false when the op budget is exhausted.
  bool fill(Chunk& ch) {
    ch.n = 0;
    const uint64_t n = c_.num_records;
    while (ch.n < Chunk::kCap && (p_.ops == 0 || i_ < p_.ops)) {
      uint64_t id = 0;
      uint8_t t = kPut, exp = 1;
      uint32_t off = 0;
      switch (p_.w) {
        case Workload::Load: {
          const uint64_t rec = c_.sequential ? i_ : load_perm_(i_);
          id = 2 * rec;
          off = pool_.offset_for(rec, 0, c_.seed);
          break;
        }
        case Workload::Update: {
          const uint64_t pos = i_ % n, pass = i_ / n;
          const uint64_t rec = c_.sequential ? pos : update_perm_(pos);
          id = 2 * rec;
          off = pool_.offset_for(rec, 1 + pass + (uint64_t{phase_index_} << 32), c_.seed);
          break;
        }
        case Workload::ReadPoint: {
          t = kGet;
          const uint64_t rec = splitmix64_next(rng_) % n;
          const bool missing = unit(splitmix64_next(rng_)) < p_.missing_ratio;
          id = missing ? 2 * rec + 1 : 2 * rec;
          exp = missing ? 0 : 1;
          break;
        }
        case Workload::ReadRange: {
          t = kScan;
          const uint64_t rec = splitmix64_next(rng_) % (n - p_.range_len + 1);  // full-length scans
          id = 2 * rec;
          break;
        }
        case Workload::Mixed: {
          const uint64_t rec = splitmix64_next(rng_) % n;
          id = 2 * rec;
          if (unit(splitmix64_next(rng_)) < p_.read_ratio) {
            t = kGet;
          } else {
            t = kPut;
            off = pool_.offset_for(rec, 0x8000000000ULL + i_, c_.seed);
          }
          break;
        }
      }
      encode_key(id, &ch.keys[ch.n * c_.key_size], c_.key_size);
      ch.voff[ch.n] = off;
      ch.type[ch.n] = t;
      ch.expect_found[ch.n] = exp;
      digest_ = mix64(digest_ ^ (id * 4 + t) ^ (uint64_t{off} << 32));
      ++i_;
      if (i_ == kPrefixOps) digest_prefix_ = digest_;
      ++ch.n;
    }
    return ch.n > 0;
  }

  uint64_t generated() const { return i_; }
  uint64_t digest() const { return digest_; }
  // Digest after the first kPrefixOps ops (or of everything if fewer were
  // generated); lets duration-bounded phases be compared across engines.
  uint64_t digest_prefix() const { return i_ >= kPrefixOps ? digest_prefix_ : digest_; }
  static constexpr uint64_t kPrefixOps = 65536;

 private:
  static double unit(uint64_t r) { return (r >> 11) * (1.0 / 9007199254740992.0); }
  const Config& c_;
  const PhaseSpec& p_;
  const ValuePool& pool_;
  size_t phase_index_;
  uint64_t rng_ = 0;
  Permutation load_perm_, update_perm_;
  uint64_t i_ = 0;
  uint64_t digest_ = 0xCBF29CE484222325ULL;
  uint64_t digest_prefix_ = 0;
};

// ---------------------------------------------------------------------------
// Shared counters (worker writes, stats thread reads). All cumulative per run.
// ---------------------------------------------------------------------------
struct alignas(64) Counters {
  std::atomic<uint64_t> ops{0}, write_ops{0}, read_ops{0}, scan_ops{0};
  std::atomic<uint64_t> bytes_written{0}, bytes_read{0};
  std::atomic<uint64_t> commits{0}, not_found{0}, gen_ns{0};
};

// Relaxed single-writer increment (no RMW needed; only the worker writes).
inline void bump(std::atomic<uint64_t>& a, uint64_t d) {
  a.store(a.load(std::memory_order_relaxed) + d, std::memory_order_relaxed);
}

constexpr int64_t kHistMaxNs = 3600LL * 1000 * 1000 * 1000;  // 1 hour
constexpr int kHistSigFigs = 3;

struct Hist {
  hdr_histogram* h = nullptr;
  Hist() {
    if (hdr_init(1, kHistMaxNs, kHistSigFigs, &h) != 0) die("hdr_init failed");
  }
  ~Hist() { hdr_close(h); }
  Hist(const Hist&) = delete;
  Hist& operator=(const Hist&) = delete;
};

struct Recorder {
  hdr_interval_recorder r;
  hdr_histogram* spare = nullptr;
  Recorder() {
    if (hdr_interval_recorder_init_all(&r, 1, kHistMaxNs, kHistSigFigs) != 0) die("interval recorder init failed");
    if (hdr_init(1, kHistMaxNs, kHistSigFigs, &spare) != 0) die("hdr_init failed");
  }
  ~Recorder() {
    hdr_interval_recorder_destroy(&r);
    hdr_close(spare);
  }
  // Returns the histogram holding everything recorded since the last call.
  // The caller must hand it back via `spare` next time (we keep it ourselves).
  hdr_histogram* sample() {
    hdr_reset(spare);
    hdr_histogram* got = hdr_interval_recorder_sample_and_recycle(&r, spare);
    spare = got;  // `got` is now inactive; reused as the recycle target next time
    return got;
  }
};

json percentiles(const hdr_histogram* h) {
  json j;
  const int64_t n = hdr_total_count(h);
  j["count"] = n;
  if (n == 0) return j;
  double sum = 0;
  hdr_iter it;
  hdr_iter_recorded_init(&it, h);
  while (hdr_iter_next(&it)) sum += static_cast<double>(it.count) * static_cast<double>(it.highest_equivalent_value);
  j["mean_ns_upper"] = sum / static_cast<double>(n);
  j["min_ns"] = hdr_min(h);
  for (double p : {50.0, 90.0, 99.0, 99.9, 99.99}) {
    std::ostringstream k;
    k << "p" << p << "_ns";
    j[k.str()] = hdr_value_at_percentile(h, p);
  }
  j["max_ns"] = hdr_max(h);
  return j;
}

void write_hist_csv(const hdr_histogram* h, const fs::path& path) {
  std::ofstream f(path);
  f << "lowest_equivalent_ns,highest_equivalent_ns,count\n";
  hdr_iter it;
  hdr_iter_recorded_init(&it, h);
  while (hdr_iter_next(&it))
    f << it.lowest_equivalent_value << "," << it.highest_equivalent_value << "," << it.count << "\n";
}

// ---------------------------------------------------------------------------
// Stats thread: one row per interval to harness_timeseries.csv and
// engine_stats_timeseries.csv. Started per phase (and per settle period).
// ---------------------------------------------------------------------------
class Sampler {
 public:
  Sampler(Engine* e, Counters* c, Recorder* op, Recorder* commit, FILE* hcsv, FILE* ecsv, int interval_ms)
      : e_(e), c_(c), op_(op), commit_(commit), hcsv_(hcsv), ecsv_(ecsv), interval_ms_(interval_ms) {}

  void start(const std::string& label, Hist* op_total, Hist* commit_total) {
    label_ = label;
    op_total_ = op_total;
    commit_total_ = commit_total;
    stop_ = false;
    th_ = std::thread([this] { loop(); });
  }
  // Idempotent. Called on every exit path (normal end, exceptions via
  // SamplerGuard, destructor) so the thread never outlives the histograms it
  // writes into and a joinable std::thread is never destroyed (std::terminate).
  void stop() {
    if (!th_.joinable()) return;
    {
      std::lock_guard<std::mutex> g(mu_);
      stop_ = true;
    }
    cv_.notify_all();
    th_.join();
    op_total_ = commit_total_ = nullptr;
  }
  ~Sampler() { stop(); }
  uint64_t late_wakeups() const { return late_; }
  uint64_t sample_errors() const { return sample_errors_; }
  const std::string& last_sample_error() const { return last_error_; }

 private:
  void loop() {
    auto next = SteadyClock::now() + std::chrono::milliseconds(interval_ms_);
    std::unique_lock<std::mutex> lk(mu_);
    for (;;) {
      if (cv_.wait_until(lk, next, [this] { return stop_; })) break;
      emit();
      next += std::chrono::milliseconds(interval_ms_);
      const auto now = SteadyClock::now();
      if (next < now) {  // we fell behind (stalled machine); don't burst-catch-up
        ++late_;
        next = now + std::chrono::milliseconds(interval_ms_);
      }
    }
    emit();  // final row at phase end: captures the tail of the phase
  }

  void emit() {
    hdr_histogram* oh = op_->sample();
    hdr_histogram* ch = commit_->sample();
    if (op_total_) hdr_add(op_total_->h, oh);
    if (commit_total_) hdr_add(commit_total_->h, ch);
    const int64_t ems = epoch_ms(), mns = mono_ns();
    auto pct = [](hdr_histogram* h, double p) { return hdr_total_count(h) ? hdr_value_at_percentile(h, p) : 0; };
    std::fprintf(hcsv_,
                 "%lld,%lld,%s,%llu,%llu,%llu,%llu,%llu,%llu,%llu,%llu,%lld,%lld,%lld,%lld,%lld,%lld,%lld,%lld,%lld,%llu\n",
                 (long long)ems, (long long)mns, label_.c_str(), (unsigned long long)c_->ops.load(),
                 (unsigned long long)c_->write_ops.load(), (unsigned long long)c_->read_ops.load(),
                 (unsigned long long)c_->scan_ops.load(), (unsigned long long)c_->bytes_written.load(),
                 (unsigned long long)c_->bytes_read.load(), (unsigned long long)c_->commits.load(),
                 (unsigned long long)c_->not_found.load(), (long long)hdr_total_count(oh), (long long)pct(oh, 50),
                 (long long)pct(oh, 99), (long long)pct(oh, 99.9), (long long)(hdr_total_count(oh) ? hdr_max(oh) : 0),
                 (long long)hdr_total_count(ch), (long long)pct(ch, 50), (long long)pct(ch, 99),
                 (long long)(hdr_total_count(ch) ? hdr_max(ch) : 0), (unsigned long long)c_->gen_ns.load());
    std::fflush(hcsv_);  // so a crash keeps every completed interval

    const int64_t t0 = mono_ns();
    // An exception escaping this thread would std::terminate the harness
    // mid-run with no summary. Log the row as -1s instead and count it.
    try {
      e_->sample_stats(&vals_);
    } catch (const std::exception& ex) {
      ++sample_errors_;
      last_error_ = ex.what();
      vals_.assign(n_cols_, -1);
    }
    if (vals_.size() != n_cols_) vals_.resize(n_cols_, -1);
    const int64_t sample_us = (mono_ns() - t0) / 1000;
    std::fprintf(ecsv_, "%lld,%lld,%s", (long long)ems, (long long)mns, label_.c_str());
    for (int64_t v : vals_) std::fprintf(ecsv_, ",%lld", (long long)v);
    std::fprintf(ecsv_, ",%lld\n", (long long)sample_us);
    std::fflush(ecsv_);
  }

  Engine* e_;
  Counters* c_;
  Recorder *op_, *commit_;
  FILE *hcsv_, *ecsv_;
  int interval_ms_;
  std::string label_;
  Hist *op_total_ = nullptr, *commit_total_ = nullptr;
  std::thread th_;
  std::mutex mu_;
  std::condition_variable cv_;
  bool stop_ = false;
  uint64_t late_ = 0;
  uint64_t sample_errors_ = 0;
  std::string last_error_;
  size_t n_cols_ = e_->stat_columns().size();
  std::vector<int64_t> vals_;
};

// Stops the sampler when a scope exits by any path, including exceptions.
struct SamplerGuard {
  Sampler& s;
  ~SamplerGuard() { s.stop(); }
};

const char* kHarnessHeader =
    "epoch_ms,mono_ns,phase,cum_ops,cum_write_ops,cum_read_ops,cum_scan_ops,"
    "cum_logical_bytes_written,cum_logical_bytes_read,cum_commits,cum_not_found,"
    "interval_lat_count,interval_lat_p50_ns,interval_lat_p99_ns,interval_lat_p999_ns,interval_lat_max_ns,"
    "interval_commit_count,interval_commit_p50_ns,interval_commit_p99_ns,interval_commit_max_ns,cum_gen_ns\n";

// ---------------------------------------------------------------------------
// Phase runner: the timed loop.
// ---------------------------------------------------------------------------
struct PhaseResult {
  json j;
  bool valid = true;
};

PhaseResult run_phase(Engine* e, bool is_null, const Config& c, const PhaseSpec& p, size_t idx, const ValuePool& pool,
                      Counters& cnt, Recorder& op_rec, Recorder& commit_rec, Sampler& sampler, const fs::path& out) {
  OpStream stream(c, p, idx, pool);
  Chunk ch(c.key_size);
  std::vector<char> vbuf(std::max<size_t>(c.value_size, 64));  // read target, reused

  Hist op_total, commit_total;
  const uint64_t ops0 = cnt.ops.load(), bw0 = cnt.bytes_written.load(), br0 = cnt.bytes_read.load();
  const uint64_t commits0 = cnt.commits.load(), nf0 = cnt.not_found.load(), gen0 = cnt.gen_ns.load();
  uint64_t unexpected_missing = 0, unexpected_found = 0, size_mismatch = 0, short_scans = 0, clamped = 0;
  const uint64_t allocs0 = g_timed_allocs.load();

  const size_t ks = c.key_size, vs = c.value_size;
  const uint64_t N = c.sync_every_n_ops;
  uint64_t since_commit = 0;
  bool interrupted = false;

  const int64_t start_ems = epoch_ms();
  sampler.start(p.name, &op_total, &commit_total);
  SamplerGuard sampler_guard{sampler};  // stops the thread even if the loop throws
  const auto t_start = SteadyClock::now();
  const auto deadline = p.duration_s > 0
                            ? t_start + std::chrono::nanoseconds(static_cast<int64_t>(p.duration_s * 1e9))
                            : SteadyClock::time_point::max();

  size_t pos = 0;
  ch.n = 0;
  for (;;) {
    if (pos == ch.n) {
      const auto g0 = SteadyClock::now();
      const bool more = stream.fill(ch);
      bump(cnt.gen_ns, std::chrono::duration_cast<std::chrono::nanoseconds>(SteadyClock::now() - g0).count());
      if (!more) break;
      pos = 0;
    }
    const char* key = &ch.keys[pos * ks];
    const uint8_t type = ch.type[pos];
    const uint32_t voff = ch.voff[pos];
    const uint8_t expect = ch.expect_found[pos];
    ++pos;

    // ---- timed region: engine call (+ commit if this op closes the group) ----
    bool committed = false;
    int64_t commit_ns = 0;
    size_t vlen = 0, got = 0;
    uint64_t scan_bytes = 0;
    bool found = false;
    const auto t0 = SteadyClock::now();
    t_in_timed = true;
    if (type == kPut) {
      e->put(key, ks, pool.at(voff), vs);
      if (++since_commit == N) {
        const auto c0 = SteadyClock::now();
        e->commit();
        commit_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(SteadyClock::now() - c0).count();
        committed = true;
        since_commit = 0;
      }
    } else if (type == kGet) {
      found = e->get(key, ks, vbuf.data(), vbuf.size(), &vlen);
    } else {
      got = e->scan(key, ks, p.range_len, vbuf.data(), vbuf.size(), &scan_bytes);
    }
    t_in_timed = false;
    const auto t1 = SteadyClock::now();
    // ---- end timed region ----

    int64_t ns = std::chrono::duration_cast<std::chrono::nanoseconds>(t1 - t0).count();
    if (ns > kHistMaxNs) { ++clamped; ns = kHistMaxNs; }
    hdr_interval_recorder_record_value(&op_rec.r, ns < 1 ? 1 : ns);
    if (committed) {
      if (commit_ns > kHistMaxNs) commit_ns = kHistMaxNs;
      hdr_interval_recorder_record_value(&commit_rec.r, commit_ns < 1 ? 1 : commit_ns);
      bump(cnt.commits, 1);
    }
    if (type == kPut) {
      bump(cnt.write_ops, 1);
      bump(cnt.bytes_written, ks + vs);  // logical bytes = key + value
    } else if (type == kGet) {
      bump(cnt.read_ops, 1);
      if (found) {
        bump(cnt.bytes_read, ks + vlen);
        // The null engine answers "found" for every key; skip content checks.
        if (!is_null && vlen != vs) ++size_mismatch;
        if (!is_null && !expect) ++unexpected_found;
      } else {
        bump(cnt.not_found, 1);
        if (!is_null && expect) ++unexpected_missing;
      }
    } else {
      bump(cnt.scan_ops, 1);
      bump(cnt.bytes_read, scan_bytes);
      if (!is_null && got != p.range_len) ++short_scans;
    }
    bump(cnt.ops, 1);

    if (t1 >= deadline) break;
    if (g_stop_requested.load(std::memory_order_relaxed)) {
      interrupted = true;
      break;
    }
  }
  // Close the last (partial) commit group. Timed as a commit, not as an op.
  if (since_commit > 0) {
    const auto c0 = SteadyClock::now();
    e->commit();
    const int64_t cns = std::min<int64_t>(
        std::chrono::duration_cast<std::chrono::nanoseconds>(SteadyClock::now() - c0).count(), kHistMaxNs);
    hdr_interval_recorder_record_value(&commit_rec.r, cns < 1 ? 1 : cns);
    bump(cnt.commits, 1);
  }
  const auto t_end = SteadyClock::now();
  sampler.stop();  // final row includes the tail and the final commit
  const int64_t end_ems = epoch_ms();

  PhaseResult r;
  json& j = r.j;
  j["name"] = p.name;
  j["workload"] = p.workload_str;
  j["spec"] = p.raw;
  j["start_epoch_ms"] = start_ems;
  j["end_epoch_ms"] = end_ems;
  j["wall_s"] = std::chrono::duration<double>(t_end - t_start).count();
  j["ops"] = cnt.ops.load() - ops0;
  j["ops_generated"] = stream.generated();
  j["logical_bytes_written"] = cnt.bytes_written.load() - bw0;
  j["logical_bytes_read"] = cnt.bytes_read.load() - br0;
  j["commits"] = cnt.commits.load() - commits0;
  j["not_found"] = cnt.not_found.load() - nf0;
  j["gen_ns"] = cnt.gen_ns.load() - gen0;
  j["timed_region_allocations"] = g_timed_allocs.load() - allocs0;
  j["latency_hist_clamped"] = clamped;
  j["interrupted"] = interrupted;
  j["sampler_late_wakeups"] = sampler.late_wakeups();
  j["engine_stats_sample_errors"] = sampler.sample_errors();
  if (sampler.sample_errors()) j["engine_stats_last_error"] = sampler.last_sample_error();
  {
    std::ostringstream d, dp;
    d << std::hex << stream.digest();
    dp << std::hex << stream.digest_prefix();
    j["stream_digest"] = d.str();
    j["stream_digest_prefix"] = dp.str();
    j["stream_digest_prefix_ops"] = std::min<uint64_t>(stream.generated(), OpStream::kPrefixOps);
  }
  j["op_latency"] = percentiles(op_total.h);
  j["commit_latency"] = percentiles(commit_total.h);
  j["checks"] = {{"unexpected_missing", unexpected_missing},
                 {"unexpected_found", unexpected_found},
                 {"value_size_mismatch", size_mismatch},
                 {"short_scans", short_scans}};
  r.valid = !interrupted && unexpected_missing == 0 && unexpected_found == 0 && size_mismatch == 0 && short_scans == 0;
  j["valid"] = r.valid;

  std::vector<int64_t> final_vals;
  e->sample_stats(&final_vals);
  json fs_ = json::object();
  auto cols = e->stat_columns();
  for (size_t i = 0; i < cols.size() && i < final_vals.size(); ++i) fs_[cols[i]] = final_vals[i];
  j["final_engine_stats"] = fs_;

  write_hist_csv(op_total.h, out / ("latency_hist_" + p.name + ".csv"));
  write_hist_csv(commit_total.h, out / ("latency_hist_" + p.name + "_commit.csv"));
  std::ofstream(out / ("engine_stats_" + p.name + ".txt")) << e->stats_dump();
  return r;
}

void write_json(const fs::path& path, const json& j) {
  const fs::path tmp = path.string() + ".tmp";
  {
    std::ofstream f(tmp);
    f << j.dump(2) << "\n";
  }
  fs::rename(tmp, path);  // atomic replace: summary.json is never half-written
}

// The harness's own cumulative I/O counters, read after the engine is closed.
// The monitor samples once per interval and loses the tail between its last
// sample and process exit (final commit, close, compaction shutdown); this
// closes that gap. Same sources as the monitor's process-level series.
json self_io_counters() {
  json j;
#ifdef __APPLE__
  rusage_info_v4 ri{};
  if (proc_pid_rusage(getpid(), RUSAGE_INFO_V4, reinterpret_cast<rusage_info_t*>(&ri)) == 0) {
    j["source"] = "proc_pid_rusage(RUSAGE_INFO_V4)";
    j["ri_diskio_bytesread"] = ri.ri_diskio_bytesread;
    j["ri_diskio_byteswritten"] = ri.ri_diskio_byteswritten;
    j["ri_logical_writes"] = ri.ri_logical_writes;
    j["ri_pageins"] = ri.ri_pageins;
  }
#else
  std::ifstream f("/proc/self/io");
  std::string k;
  uint64_t v;
  j["source"] = "/proc/self/io";
  while (f >> k >> v) {
    if (!k.empty() && k.back() == ':') k.pop_back();
    j[k] = v;
  }
#endif
  j["epoch_ms"] = epoch_ms();
  return j;
}

bool dir_nonempty(const fs::path& d) { return fs::exists(d) && !fs::is_empty(d); }

int usage() {
  std::cerr << "usage: bench --engine rocksdb|lmdb|null --config FILE --data-dir DIR --out DIR\n"
               "             [--start-gate FILE] [--allow-non-release]\n"
               "       bench --print-build-info\n"
               "       bench --gen-only --config FILE   (print per-phase stream digests, no engine)\n";
  return 2;
}

}  // namespace
}  // namespace bench

int main(int argc, char** argv) {
  using namespace bench;
  std::string engine_name, config_path, data_dir, out_dir;
  std::string start_gate;
  bool allow_non_release = false, print_build = false, gen_only = false;
  for (int i = 1; i < argc; ++i) {
    std::string a = argv[i];
    auto next = [&]() -> std::string {
      if (i + 1 >= argc) die("missing value for " + a);
      return argv[++i];
    };
    if (a == "--engine") engine_name = next();
    else if (a == "--config") config_path = next();
    else if (a == "--data-dir") data_dir = next();
    else if (a == "--out") out_dir = next();
    else if (a == "--allow-non-release") allow_non_release = true;
    else if (a == "--start-gate") start_gate = next();
    else if (a == "--print-build-info") print_build = true;
    else if (a == "--gen-only") gen_only = true;
    else return usage();
  }
  if (print_build) {
    std::cout << build_info().dump(2) << std::endl;
    return 0;
  }
  if (config_path.empty()) return usage();

  json raw;
  try {
    std::ifstream f(config_path);
    if (!f) die("cannot open config " + config_path);
    raw = json::parse(f);
  } catch (const json::exception& e) {
    die(std::string("config parse error: ") + e.what());
  }
  const Config cfg = parse_config(raw);
  const ValuePool pool(cfg.seed, cfg.value_size);

  if (gen_only) {
    // Engine-independent stream digests: same seed => same output on every
    // machine. Duration-bounded phases are digested over their first
    // kPrefixOps ops only.
    json res = json::array();
    for (size_t i = 0; i < cfg.phases.size(); ++i) {
      PhaseSpec p = cfg.phases[i];
      if (p.ops == 0) p.ops = OpStream::kPrefixOps;
      OpStream s(cfg, p, i, pool);
      Chunk ch(cfg.key_size);
      while (s.fill(ch)) {}
      std::ostringstream d, dp;
      d << std::hex << s.digest();
      dp << std::hex << s.digest_prefix();
      res.push_back({{"phase", p.name}, {"ops", s.generated()}, {"stream_digest", d.str()},
                     {"stream_digest_prefix", dp.str()}});
    }
    std::ostringstream pd;
    pd << std::hex << pool.digest();
    std::cout << json{{"value_pool_digest", pd.str()}, {"phases", res}}.dump(2) << std::endl;
    return 0;
  }

  if (engine_name.empty() || out_dir.empty()) return usage();
  if (data_dir.empty()) die("--data-dir is required (the harness refuses to guess where to write)");
  if (std::string(BENCH_BUILD_TYPE) != "Release" && !allow_non_release)
    die(std::string("binary was built as '") + BENCH_BUILD_TYPE + "', not Release; rebuild or pass --allow-non-release");

  std::unique_ptr<Engine> engine;
  if (engine_name == "rocksdb") engine = make_rocksdb_engine();
  else if (engine_name == "lmdb") engine = make_lmdb_engine();
  else if (engine_name == "null") engine = make_null_engine();
  else die("unknown engine " + engine_name);

  const fs::path out = fs::absolute(out_dir);
  fs::create_directories(out);
  const fs::path ddir = fs::absolute(data_dir);
  if (!fs::is_directory(ddir)) die("--data-dir does not exist or is not a directory: " + ddir.string());
  const fs::path edir = ddir / engine_name;  // the only place the engine writes
  const bool has_load = cfg.phases.front().w == Workload::Load;
  if (has_load && dir_nonempty(edir))
    die("engine dir " + edir.string() + " is not empty; the orchestrator must wipe it (the harness never deletes)");
  if (!has_load && !dir_nonempty(edir)) die("no load phase and no existing dataset in " + edir.string());

  std::signal(SIGINT, on_signal);
  std::signal(SIGTERM, on_signal);

  OpenParams op;
  op.dir = edir.string();
  op.durable = cfg.durable;
  op.expected_dataset_bytes = cfg.num_records * (cfg.key_size + cfg.value_size);
  if (!cfg.engine_options.contains(engine_name)) die("config.engine_options has no '" + engine_name + "' block");
  op.options = cfg.engine_options.at(engine_name);

  json summary;
  summary["engine"] = engine_name;
  summary["config"] = cfg.raw;
  summary["derived"] = {{"num_records", cfg.num_records},
                        {"logical_dataset_bytes", op.expected_dataset_bytes},
                        {"value_pool_digest", [&] { std::ostringstream s; s << std::hex << pool.digest(); return s.str(); }()}};
  summary["build"] = build_info();
  summary["pid"] = static_cast<long>(getpid());
  summary["data_dir"] = edir.string();
  summary["phases"] = json::array();
  summary["status"] = "running";

  // Start gate: wait (before ANY engine I/O, including open) until the
  // orchestrator creates this file. It does so only after the monitor has
  // written its baseline sample; otherwise the first I/O would be missed by
  // the device-level series. (Found during calibration: without a gate the
  // monitor missed ~70% of a 1 GiB write.)
  if (!start_gate.empty()) {
    std::cout << "waiting for start gate " << start_gate << std::endl;
    while (!fs::exists(start_gate) && !g_stop_requested.load())
      std::this_thread::sleep_for(std::chrono::milliseconds(10));
  }
  summary["start_gate_released_epoch_ms"] = epoch_ms();

  try {
    engine->open(op);
    summary["engine_version"] = engine->version();
    summary["effective_engine_config"] = engine->effective_config();
    write_json(out / "summary.json", summary);

    FILE* hcsv = std::fopen((out / "harness_timeseries.csv").c_str(), "w");
    FILE* ecsv = std::fopen((out / "engine_stats_timeseries.csv").c_str(), "w");
    if (!hcsv || !ecsv) die("cannot open CSV outputs in " + out.string());
    std::fputs(kHarnessHeader, hcsv);
    std::fputs("epoch_ms,mono_ns,phase", ecsv);
    for (const auto& col : engine->stat_columns()) std::fprintf(ecsv, ",%s", col.c_str());
    std::fputs(",sample_us\n", ecsv);
    std::fflush(hcsv);
    std::fflush(ecsv);

    Counters cnt;
    Recorder op_rec, commit_rec;
    Sampler sampler(engine.get(), &cnt, &op_rec, &commit_rec, hcsv, ecsv, cfg.interval_ms);
    bool all_valid = true;

    for (size_t i = 0; i < cfg.phases.size() && !g_stop_requested.load(); ++i) {
      const PhaseSpec& p = cfg.phases[i];
      json settle = nullptr;
      if (p.settle_before) {
        std::cout << "settle before " << p.name << " ..." << std::endl;
        const int64_t s0 = epoch_ms();
        sampler.start("settle:" + p.name, nullptr, nullptr);  // keep sampling engine stats
        std::string what;
        {
          SamplerGuard g{sampler};
          what = engine->settle(p.settle_timeout_s, g_stop_requested);
        }
        settle = {{"start_epoch_ms", s0}, {"end_epoch_ms", epoch_ms()}, {"result", what}};
        if (g_stop_requested.load()) {  // stopped during settle: don't start the phase
          summary["interrupted_during_settle_before"] = p.name;
          summary["settle_interrupted"] = settle;
          break;
        }
      }
      std::cout << "phase " << p.name << " start" << std::endl;
      PhaseResult r = run_phase(engine.get(), engine_name == "null", cfg, p, i, pool, cnt, op_rec, commit_rec,
                                sampler, out);
      r.j["settle_before"] = settle;
      all_valid &= r.valid;
      summary["phases"].push_back(r.j);
      write_json(out / "summary.json", summary);
      std::cout << "phase " << p.name << " done: ops=" << r.j["ops"] << " wall_s=" << r.j["wall_s"]
                << " valid=" << r.valid << std::endl;
    }
    // Close the engine and read the process I/O counters FIRST, before the
    // harness copies artifacts (RocksDB LOG/OPTIONS can be many MB) or writes
    // more output; otherwise those non-engine writes would inflate the
    // process-level write amplification. The only harness output already
    // inside this value is what the stats thread and summary.json wrote during
    // the run; its size is recorded alongside so analysis can subtract it.
    std::fclose(hcsv);
    std::fclose(ecsv);
    engine->close();
    json io = self_io_counters();
    uint64_t own = 0;
    for (const auto& f : fs::directory_iterator(out))
      if (f.is_regular_file() && f.path().filename() != "stdout.log" && f.path().filename() != "stderr.log")
        own += f.file_size();
    io["harness_output_bytes_in_out_dir_at_read"] = own;
    io["note"] = "read after engine close, before artifact copies; includes harness CSV/summary writes "
                 "(approx. harness_output_bytes_in_out_dir_at_read; summary.json rewrites make it a lower bound)";
    summary["process_io_at_exit"] = io;
    engine->save_artifacts(out.string());
    summary["status"] = g_stop_requested.load() ? "interrupted" : (all_valid ? "ok" : "invalid");
    summary["finished_epoch_ms"] = epoch_ms();
    write_json(out / "summary.json", summary);
    if (summary["status"] != "ok") {
      std::cerr << "bench: run status " << summary["status"] << std::endl;
      return 3;
    }
  } catch (const std::exception& ex) {
    summary["status"] = "error";
    summary["error"] = ex.what();
    write_json(out / "summary.json", summary);
    std::cerr << "bench: error: " << ex.what() << std::endl;
    return 1;
  }
  return 0;
}
