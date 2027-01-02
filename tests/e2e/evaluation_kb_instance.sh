#!/usr/bin/env bash
# 一轮一实例。仅读取 Ollama 模型文件，Qdrant 与 SQLite 均不挂载已有数据。
set -euo pipefail
tag="${1:?run tag required}"
[[ "$tag" =~ ^[a-z0-9-]+$ ]] || exit 2
root="$(cd "$(dirname "$0")/../.." && pwd)"
source_dir="${N_AGENT_E2E_KB_SOURCE:-$root/../n-kb}"
models="${N_AGENT_E2E_OLLAMA_MODELS:-$HOME/install/ollama/models}"
name="kb-$tag"
collection="e2e-kb-index-$tag"
kb_id=""
model_id=""
vector_id=""
init_py=""
cleanup() {
  local rc=$?
  trap - EXIT
  [ -z "$init_py" ] || rm -f "$init_py"
  if [ -n "$kb_id" ]; then docker rm -fv "$kb_id" >/dev/null || rc=1; fi
  if [ -n "$model_id" ]; then docker rm -fv "$model_id" >/dev/null || rc=1; fi
  if [ -n "$vector_id" ]; then docker rm -fv "$vector_id" >/dev/null || rc=1; fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
test -f "$source_dir/app/main.py" || { echo "缺少 N-KB 源码，设置 N_AGENT_E2E_KB_SOURCE" >&2; exit 2; }
# 向量库只监听本轮容器的 loopback。N-KB 加入其网络命名空间。
vector_id="$(docker run --pull=never -d --network none --name "$name" \
  -e QDRANT__SERVICE__HOST=127.0.0.1 -e QDRANT__TELEMETRY_DISABLED=true \
  qdrant/qdrant:v1.18.2@sha256:75eab8c4ba42096724fdcfde8b4de0b5713d529dde32f285a1f86fdcb2c9e50c)"
model_id="$(docker run --pull=never -d --network "container:$vector_id" \
  --mount "type=bind,source=$models,target=/root/.ollama/models,readonly" \
  ollama/ollama@sha256:46399ef084d97b381955b5dc585c5d836dbe7ed3f79f170d1c04660fed511e3a)"
kb_id="$(docker run --pull=never -d --network "container:$vector_id" \
  --mount "type=bind,source=$source_dir/app,target=/app/app,readonly" \
  -e N_KB_QDRANT_COLLECTION="$collection" -e N_KB_QDRANT_URL=http://127.0.0.1:6333 \
  -e N_KB_EMBEDDING_BASE_URL=http://127.0.0.1:11434 -e N_KB_EMBEDDING_TIMEOUT_SECONDS=120 \
  n-kb-n-kb)"
# 检索前建立空集合，以真实 embedding 维数初始化，禁止在探测中写入默认库。
# 初始化脚本经 docker cp 送入容器后执行，不占用 docker exec stdin（无 -i）。
init_py="$(mktemp "${TMPDIR:-/tmp}/e2e-kb-init-$tag.XXXXXX")"
cat > "$init_py" <<'PY'
import sys, time, httpx
from qdrant_client import QdrantClient, models
for _ in range(60):
    try:
        if httpx.get("http://127.0.0.1:8212/openapi.json").is_success:
            break
    except httpx.TransportError:
        pass
    time.sleep(1)
else:
    raise RuntimeError("N-KB startup timed out")
embedding = httpx.post("http://127.0.0.1:11434/api/embed", json={
    "model": "bge-m3", "input": "dimension probe"}, timeout=120).raise_for_status().json()
QdrantClient(url="http://127.0.0.1:6333").create_collection(
    sys.argv[1], vectors_config=models.VectorParams(
        size=len(embedding["embeddings"][0]), distance=models.Distance.COSINE))
PY
docker cp "$init_py" "$kb_id":/tmp/e2e-kb-init-$tag.py
docker exec "$kb_id" python /tmp/e2e-kb-init-$tag.py "$collection"
rm -f "$init_py"
docker exec "$kb_id" rm -f /tmp/e2e-kb-init-$tag.py >/dev/null 2>&1 || true
docker run --rm --pull=never --network "container:$vector_id" \
  -e N_AGENT_KB_ENABLED=true -e N_AGENT_KB_BASE_URL=http://127.0.0.1:8212 \
  -e N_AGENT_E2E_KB_RUN_TAG="$tag" -e PYTHONPATH=/app \
  --mount "type=bind,source=$root/tests/e2e/evaluation_kb_checker.py,target=/app/locals/eval-e2e-kb-checker-$tag.py,readonly" \
  --mount "type=bind,source=$root/tests/e2e/evaluation_kb_adapter.py,target=/app/locals/eval-e2e-kb-adapter-$tag.py,readonly" \
  --mount "type=bind,source=$root/evaluations/datasets/kb-smoke-v1,target=/app/locals/eval-e2e-datasets-$tag/kb-smoke-v1,readonly" \
  "${2:?n-agent image required}" python "/app/locals/eval-e2e-kb-adapter-$tag.py"
