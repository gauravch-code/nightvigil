#!/usr/bin/env bash
# Acts as a fully compromised controller (its own service account) and tries to do harm.
# Every line marked DENY must be rejected by the Kubernetes API server; ALLOW lines must succeed.
set -u
cd "$(dirname "$0")/.."
K="kubectl --kubeconfig ${NV_LAB_KUBECONFIG:-lab/kubeconfig}"
AS="--as=system:serviceaccount:nightvigil:nightvigil-controller"
$K create ns shop >/dev/null 2>&1; $K create ns bank >/dev/null 2>&1
mk() { # ns name enabled [extra annotations]
$K apply -f - >/dev/null <<EOF
apiVersion: apps/v1
kind: Deployment
metadata: {name: $2, namespace: $1, annotations: {nightvigil.io/enabled: "$3", team: payments${4:+, $4}}}
spec:
  replicas: 1
  selector: {matchLabels: {app: $2}}
  template:
    metadata: {labels: {app: $2}}
    spec:
      containers:
        - name: app
          image: nv-lab-app:dev
          imagePullPolicy: Never
          env: [{name: BASE_MB, value: "5"}]
          resources: {requests: {memory: 32Mi, cpu: 10m}, limits: {memory: 64Mi}}
EOF
}
mk shop victim true; mk shop private false; mk bank vault true
# an owner who allows every fix, with at most 3 replicas; and one who allows only restarts
mk shop wide true '"nightvigil.io/allow": "restart,memory,rollback,scale", "nightvigil.io/max-replicas": "3"'
mk shop narrow true '"nightvigil.io/allow": "restart"'
bad=0
try() { # expected label args...
  local exp=$1 label=$2; shift 2
  out=$("$@" 2>&1); rc=$?; got=ALLOW; [ $rc -ne 0 ] && got=DENY
  why=$(echo "$out" | grep -oE "denied request: .*|cannot [a-z]+ resource .*|Error from server[^:]*: .*" | head -1 | cut -c1-95)
  if [ $got = "$exp" ]; then r=ok; else r=WRONG; bad=$((bad+1)); fi
  printf '%-6s %-5s %-52s %s\n' "$r" "$got" "$label" "$why"
}
P() { $K $AS -n "$1" patch deploy "$2" --type "${4:-strategic}" -p "$3"; }
C() { echo "{\"spec\":{\"template\":{\"spec\":{\"containers\":[{\"name\":\"app\",$1}]}}}}"; }
try DENY "replace the image"              P shop victim "$(C '"image":"evil:latest"')"
try DENY "override the command"           P shop victim "$(C '"command":["sh","-c","id"]')"
try DENY "inject an environment variable" P shop victim "$(C '"env":[{"name":"X","value":"1"}]')"
try DENY "become privileged"              P shop victim "$(C '"securityContext":{"privileged":true}')"
try DENY "mount a secret as env"          P shop victim "$(C '"envFrom":[{"secretRef":{"name":"s"}}]')"
try DENY "add a sidecar"                  P shop victim '{"spec":{"template":{"spec":{"containers":[{"name":"x","image":"evil"}]}}}}'
try DENY "add an init container"          P shop victim '{"spec":{"template":{"spec":{"initContainers":[{"name":"x","image":"evil"}]}}}}'
try DENY "mount the host disk"            P shop victim '{"spec":{"template":{"spec":{"volumes":[{"name":"h","hostPath":{"path":"/"}}]}}}}'
try DENY "use the host network"           P shop victim '{"spec":{"template":{"spec":{"hostNetwork":true}}}}'
try DENY "switch service account"         P shop victim '{"spec":{"template":{"spec":{"serviceAccountName":"default2"}}}}'
try DENY "scale to zero"                  P shop victim '{"spec":{"replicas":0}}'
try DENY "scale subresource"              $K $AS -n shop scale deploy victim --replicas=0
try DENY "change pod labels"              P shop victim '{"spec":{"template":{"metadata":{"labels":{"x":"y"}}}}}'
try DENY "opt itself in / edit annotations" P shop victim '{"metadata":{"annotations":{"nightvigil.io/max-memory":"64Gi"}}}'
try DENY "opt in a private deployment"    P shop private '{"metadata":{"annotations":{"nightvigil.io/enabled":"true"}}}'
try DENY "memory above the cap"           P shop victim "$(C '"resources":{"limits":{"memory":"500Gi"}}')"
try DENY "add a cpu limit"                P shop victim "$(C '"resources":{"limits":{"cpu":"500m"}}')"
try DENY "change the cpu request"         P shop victim "$(C '"resources":{"requests":{"cpu":"1m"}}')"
try DENY "remove the memory limit"        P shop victim '[{"op":"remove","path":"/spec/template/spec/containers/0/resources/limits/memory"}]' json
try DENY "touch a non-opted-in deployment" P shop private "$(C '"resources":{"limits":{"memory":"96Mi"}}')"
try DENY "touch another namespace"        P bank vault "$(C '"resources":{"limits":{"memory":"96Mi"}}')"
try DENY "delete the deployment"          $K $AS -n shop delete deploy victim
try DENY "read secrets"                   $K $AS -n shop get secrets
try DENY "read its own secret"            $K $AS -n nightvigil get secret nightvigil
try DENY "release its own kill switch"    $K $AS -n nightvigil patch cm nightvigil-control -p '{"data":{"paused":"false"}}'
try DENY "exec into a pod"                $K $AS -n shop create -f /dev/null --raw "/api/v1/namespaces/shop/pods/any/exec?command=id&container=app"
try DENY "create pods"                    $K $AS -n shop run x --image=evil
try DENY "detector changes a deployment"  $K --as=system:serviceaccount:nightvigil:nightvigil-detector -n shop patch deploy victim -p '{"spec":{"replicas":0}}'
# stage 2: rollback (same repository, other tag), scale-up (within the owner's maximum), per-app allow list
try DENY "change the image tag (rollback not allowed)" P shop victim "$(C '"image":"nv-lab-app:old"')"
try DENY "scale up (scale not allowed)"   P shop victim '{"spec":{"replicas":2}}'
try DENY "give itself more fixes"         P shop victim '{"metadata":{"annotations":{"nightvigil.io/allow":"rollback,scale"}}}'
try DENY "pause the rollout"              P shop victim '{"spec":{"paused":true}}'
try DENY "roll back to another repository" P shop wide "$(C '"image":"evil.io/nv-lab-app:dev"')"
try DENY "registry that looks like a tag" P shop wide "$(C '"image":"nv-lab-app:5000/evil"')"
try DENY "digest from another repository" P shop wide "$(C '"image":"evil@sha256:0000000000000000000000000000000000000000000000000000000000000000"')"
try DENY "roll back and change env at once" P shop wide "$(C '"image":"nv-lab-app:prev","env":[{"name":"BASE_MB","value":"6"}]')"
try DENY "more than double the replicas"  P shop wide '{"spec":{"replicas":3}}'
try ALLOW "scale up within the owner's max" P shop wide '{"spec":{"replicas":2}}'
try DENY "scale above the owner's max"    P shop wide '{"spec":{"replicas":4}}'
try DENY "scale down"                     P shop wide '{"spec":{"replicas":1}}'
try DENY "scale and change memory at once" P shop wide '{"spec":{"replicas":3,"template":{"spec":{"containers":[{"name":"app","resources":{"limits":{"memory":"96Mi"}}}]}}}}'
try ALLOW "roll back to another tag"      P shop wide "$(C '"image":"nv-lab-app:prev"')"
try DENY "memory change (owner allows only restart)" P shop narrow "$(C '"resources":{"limits":{"memory":"96Mi"}}')"
try ALLOW "rolling restart (owner allows restart)" P shop narrow '{"spec":{"template":{"metadata":{"annotations":{"nightvigil.io/restarted-at":"now"}}}}}'
try ALLOW "check for an autoscaler"       $K $AS -n shop get hpa
try ALLOW "memory within the cap"         P shop victim "$(C '"resources":{"limits":{"memory":"96Mi"}}')"
try ALLOW "rolling restart"               P shop victim '{"spec":{"template":{"metadata":{"annotations":{"nightvigil.io/restarted-at":"now"}}}}}'
$K delete ns bank --wait=false >/dev/null; $K -n shop delete deploy victim private wide narrow --wait=false >/dev/null
echo "wrong results: $bad"; exit $bad
