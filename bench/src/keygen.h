// Deterministic, platform-independent key/value stream generation.
//
// Measurement-validity notes:
//  * We do NOT use std::shuffle / std::uniform_int_distribution: their output
//    is implementation-defined, so macOS (libc++) and Linux (libstdc++) would
//    produce different streams from the same seed. Everything here is integer
//    arithmetic with fixed constants, so the same seed gives the same stream
//    on every platform and for every engine.
//  * Random key order uses a keyed Feistel permutation (O(1) memory), not a
//    shuffled array: a 1e9-record shuffle would itself need 8 GB of RAM and
//    compete with the engines for page cache.
//  * Keys/values are produced in chunks OUTSIDE the per-op timer. The time spent
//    generating chunks is measured and reported (gen_ns) so it can be shown to
//    be negligible relative to wall time.
#pragma once

#include <cstdint>
#include <cstring>
#include <vector>

namespace bench {

// SplitMix64 (Steele, Lea, Flood 2014). Public-domain reference constants.
inline uint64_t splitmix64_next(uint64_t& state) {
  uint64_t z = (state += 0x9E3779B97F4A7C15ULL);
  z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
  z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
  return z ^ (z >> 31);
}

// Stateless 64-bit mixer (the SplitMix64 finalizer).
inline uint64_t mix64(uint64_t z) {
  z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
  z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
  return z ^ (z >> 31);
}

// Bijection on [0, n): 4-round balanced Feistel network over 2^(2*half) >= n,
// with cycle walking to stay inside [0, n). Expected walk length < 4.
class Permutation {
 public:
  Permutation() = default;
  Permutation(uint64_t n, uint64_t key) : n_(n) {
    int bits = 2;
    while (bits < 64 && (1ULL << bits) < n) bits += 2;  // even number of bits
    half_ = bits / 2;
    mask_ = (1ULL << half_) - 1;
    uint64_t s = key;
    for (auto& k : keys_) k = splitmix64_next(s);
  }
  uint64_t operator()(uint64_t i) const {
    uint64_t x = encrypt(i);
    while (x >= n_) x = encrypt(x);  // cycle walking
    return x;
  }

 private:
  uint64_t encrypt(uint64_t x) const {
    uint64_t l = (x >> half_) & mask_, r = x & mask_;
    for (uint64_t k : keys_) {
      uint64_t t = l ^ (mix64(r ^ k) & mask_);
      l = r;
      r = t;
    }
    return (l << half_) | r;
  }
  uint64_t n_ = 1;
  int half_ = 1;
  uint64_t mask_ = 1;
  uint64_t keys_[4] = {0, 0, 0, 0};
};

// Key layout (key_size >= 8): 8-byte big-endian id, then constant '0' padding.
// Big-endian so bytewise order == numeric order (both engines compare bytewise).
// Present record r has id 2r; "missing" lookups use id 2r+1, so missing keys are
// INTERLEAVED with present ones. If missing keys were all beyond the max key,
// RocksDB would reject them via file key ranges without ever consulting the
// bloom filter, which would not test what we want to test.
inline void encode_key(uint64_t id, char* out, size_t key_size) {
  for (int b = 7; b >= 0; --b) out[7 - b] = static_cast<char>((id >> (8 * b)) & 0xFF);
  if (key_size > 8) std::memset(out + 8, '0', key_size - 8);
}

inline uint64_t decode_key_id(const char* k) {
  uint64_t id = 0;
  for (int i = 0; i < 8; ++i) id = (id << 8) | static_cast<unsigned char>(k[i]);
  return id;
}

// A pool of pseudo-random bytes; each value is a window into the pool. Values
// are incompressible (compression is off for both engines anyway) and distinct
// per (record, version), so overwrites really change the data.
class ValuePool {
 public:
  ValuePool(uint64_t seed, size_t value_size)
      : value_size_(value_size), bytes_(kPoolBase + value_size) {
    uint64_t s = seed ^ 0xA5A5A5A5DEADBEEFULL;
    size_t i = 0;
    for (; i + 8 <= bytes_.size(); i += 8) {
      uint64_t r = splitmix64_next(s);
      std::memcpy(&bytes_[i], &r, 8);
    }
    if (i < bytes_.size()) {  // value_size not a multiple of 8: fill the tail too
      uint64_t r = splitmix64_next(s);
      std::memcpy(&bytes_[i], &r, bytes_.size() - i);
    }
    windows_ = (bytes_.size() - value_size_) / 8 + 1;  // 8-byte aligned windows
  }
  uint32_t offset_for(uint64_t record, uint64_t version, uint64_t seed) const {
    uint64_t h = mix64(record * 0x9E3779B97F4A7C15ULL ^ (version + 1) * 0xC2B2AE3D27D4EB4FULL ^ seed);
    return static_cast<uint32_t>((h % windows_) * 8);
  }
  const char* at(uint32_t off) const { return bytes_.data() + off; }
  size_t value_size() const { return value_size_; }
  uint64_t digest() const {  // identifies the pool contents in summary.json
    uint64_t h = 0;
    for (size_t i = 0; i + 8 <= bytes_.size(); i += 4096) {
      uint64_t w;
      std::memcpy(&w, &bytes_[i], 8);
      h = mix64(h ^ w);
    }
    return h;
  }

 private:
  static constexpr size_t kPoolBase = 16u << 20;  // 16 MiB
  size_t value_size_;
  std::vector<char> bytes_;
  uint64_t windows_;
};

}  // namespace bench
