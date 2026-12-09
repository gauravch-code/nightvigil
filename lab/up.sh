#!/usr/bin/env bash
# Throwaway Kubernetes (k3s in Docker) for tests and the benchmark. Never touches ~/.kube/config.
set -euo pipefail
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")/.."
KC=${NV_LAB_KUBECONFIG:-lab/kubeconfig}
docker rm -f nv-lab >/dev/null 2>&1 || true
docker run -d --name nv-lab --privileged --memory 3g -p 127.0.0.1:6550:6443 rancher/k3s:v1.33.4-k3s1 \
  server --disable traefik --disable servicelb >/dev/null
for _ in $(seq 1 60); do docker exec nv-lab kubectl get nodes 2>/dev/null | grep -q " Ready" && break; sleep 2; done
docker exec nv-lab cat /etc/rancher/k3s/k3s.yaml | sed "s#127.0.0.1:6443#127.0.0.1:6550#" > "$KC"
docker build -q -t nightvigil-detector:dev detector >/dev/null
docker build -q -t nightvigil-controller:dev controller >/dev/null
docker build -q -t nv-lab-app:dev lab/app >/dev/null
for im in nightvigil-detector:dev nightvigil-controller:dev nv-lab-app:dev; do
  docker save "$im" | docker exec -i nv-lab ctr -n k8s.io images import - >/dev/null
done
kubectl --kubeconfig "$KC" create ns shop >/dev/null
kubectl --kubeconfig "$KC" get nodes
