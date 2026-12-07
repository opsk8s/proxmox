#!/usr/bin/env bash
# CPU-only build of llama.cpp (no CUDA toolkit required). Used by the
# embedding server, which must not touch the GPUs reserved for chat.
set -euo pipefail
echo "START:"
cd "$HOME/llama.cpp"
pwd
echo "CLEANUP: rm -fr build-cpu"
rm -rf build-cpu
echo "CLEANUP COMPLETE"
echo "PULL:"
git pull
echo "PULL COMPLETE"
echo "MAKE (CPU only)"
cmake -B build-cpu \
  -DGGML_CCACHE=ON \
  -DCMAKE_BUILD_TYPE=Release
echo "MAKE COMPLETE"
echo "BUILD:"
cmake --build build-cpu --config Release -j"$(nproc)"
echo "BUILD COMPLETE"
