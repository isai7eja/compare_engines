cmake_minimum_required(VERSION 3.16)
project(bench CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

# Measurement validity: benchmark numbers from a Debug build are meaningless.
# Default to Release; the harness refuses to run a non-Release build unless
# --allow-non-release is passed (for debugging only).
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release CACHE STRING "Build type" FORCE)
endif()
# CMake's default Release flags are "-O3 -DNDEBUG"; we keep them and record them.

find_package(RocksDB CONFIG REQUIRED)
find_package(hdr_histogram CONFIG REQUIRED)
find_package(nlohmann_json CONFIG REQUIRED)
find_package(Threads REQUIRED)

find_path(LMDB_INCLUDE_DIR lmdb.h REQUIRED)
find_library(LMDB_LIBRARY NAMES lmdb REQUIRED)

add_executable(bench
  src/main.cc
  src/rocksdb_engine.cc
  src/lmdb_engine.cc
  src/null_engine.cc
)
target_include_directories(bench PRIVATE ${LMDB_INCLUDE_DIR})

# Prefer the shared RocksDB library: the static archive drags in gflags,
# snappy, zlib, lz4, zstd link deps. Compression is disabled at runtime anyway.
if(TARGET RocksDB::rocksdb-shared)
  set(ROCKSDB_TARGET RocksDB::rocksdb-shared)
else()
  set(ROCKSDB_TARGET RocksDB::rocksdb)
endif()

target_link_libraries(bench PRIVATE
  ${ROCKSDB_TARGET}
  ${LMDB_LIBRARY}
  hdr_histogram::hdr_histogram
  nlohmann_json::nlohmann_json
  Threads::Threads
)

target_compile_options(bench PRIVATE -Wall -Wextra)

# Record the build type and the exact flags in the binary so every run's
# metadata can state them (prompt requirement: print build type + flags).
string(TOUPPER "${CMAKE_BUILD_TYPE}" _BT_UPPER)
set(_FLAGS "${CMAKE_CXX_FLAGS} ${CMAKE_CXX_FLAGS_${_BT_UPPER}}")
string(STRIP "${_FLAGS}" _FLAGS)
target_compile_definitions(bench PRIVATE
  BENCH_BUILD_TYPE="${CMAKE_BUILD_TYPE}"
  BENCH_CXX_FLAGS="${_FLAGS}"
  BENCH_COMPILER_ID="${CMAKE_CXX_COMPILER_ID} ${CMAKE_CXX_COMPILER_VERSION}"
  BENCH_ROCKSDB_TARGET="${ROCKSDB_TARGET}"
  BENCH_LMDB_LIBRARY="${LMDB_LIBRARY}"
)
