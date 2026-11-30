// "null" engine: does no storage work. Used to (1) measure the harness's own
// per-op overhead and (2) prove the timed loop is allocation-free without
// engine-internal allocations muddying the count. Never use for results.
#include <atomic>
#include <cstring>

#include "engine.h"

namespace bench {

void require_exact_keys(const json& j, const std::vector<std::string>& keys, const std::string& where) {
  if (!j.is_object()) throw EngineError(where + " must be an object");
  for (const auto& k : keys)
    if (!j.contains(k)) throw EngineError(where + ": missing required key '" + k + "' (all options must be explicit)");
  for (auto it = j.begin(); it != j.end(); ++it) {
    bool known = false;
    for (const auto& k : keys) known |= (k == it.key());
    if (!known) throw EngineError(where + ": unknown key '" + it.key() + "'");
  }
}

namespace {

class NullEngine final : public Engine {
 public:
  void open(const OpenParams& p) override { require_exact_keys(p.options, {}, "engine_options.null"); }
  void close() override {}
  void put(const char*, size_t, const char* v, size_t vl) override {
    std::memcpy(sink_, v, std::min(vl, sizeof(sink_)));
  }
  bool get(const char*, size_t, char* out, size_t cap, size_t* vl) override {
    std::memcpy(out, sink_, std::min(cap, sizeof(sink_)));
    *vl = 0;
    return true;
  }
  size_t scan(const char*, size_t, size_t n, char*, size_t, uint64_t* bytes) override {
    *bytes = 0;
    return n;
  }
  void commit() override { commits_.fetch_add(1, std::memory_order_relaxed); }
  std::vector<std::string> stat_columns() const override { return {"null.commits"}; }
  void sample_stats(std::vector<int64_t>* out) override {
    out->assign(1, static_cast<int64_t>(commits_.load()));
  }
  json effective_config() override { return {{"engine", "null"}}; }
  std::string stats_dump() override { return "null engine\n"; }
  std::string version() const override { return "null"; }

 private:
  char sink_[64 * 1024];
  std::atomic<uint64_t> commits_{0};
};

}  // namespace

std::unique_ptr<Engine> make_null_engine() { return std::make_unique<NullEngine>(); }

}  // namespace bench
