# Run a 30-day pilot

For people with a Kubernetes cluster (1.30+, metrics-server) and one or two Deployments that sometimes run out
of memory. A home lab counts. You can stop at any step.

## Days 1–14: it only watches

```bash
helm install nightvigil oci://ghcr.io/gauravch-code/charts/nightvigil --version 2.0.0 \
  -n nightvigil --create-namespace --set namespaces={my-app}
kubectl -n my-app annotate deployment/my-api nightvigil.io/enabled=true
```

In `observe` mode (the default) its service account is not allowed to change Deployments at all. It records what
it would have done. Read it with:

```bash
kubectl -n nightvigil exec deploy/nightvigil-controller -- nightvigil incidents
```

For each entry, note whether you agree. That agreement rate is the number that matters most.

## Days 15–30: it asks first

```bash
helm upgrade nightvigil oci://ghcr.io/gauravch-code/charts/nightvigil --version 2.0.0 \
  -n nightvigil --reuse-values --set mode=approve
kubectl -n nightvigil exec deploy/nightvigil-controller -- nightvigil approve INCIDENT_ID
```

Only go to `auto` if you agreed with nearly everything so far.

## Off switches

```bash
kubectl -n nightvigil patch configmap nightvigil-control -p '{"data":{"paused":"true"}}'  # stop now
kubectl -n my-app annotate deployment/my-api nightvigil.io/enabled-                        # one Deployment
helm -n nightvigil uninstall nightvigil                                                     # everything
```

## What you send back

Counts and times only, no names and no logs:

```bash
kubectl -n nightvigil exec deploy/nightvigil-controller -- python -m nightvigil.pilot_report
```

Paste it into a [pilot report](../../issues/new?template=pilot.yml). Nothing is sent automatically; there is no
telemetry.

## Know before you start

* GitOps tools (Argo CD, Flux) will revert memory changes. Stay in `observe`, or exclude that field.
* One controller replica. If it is down, nothing is fixed, and nothing is made worse.
* It handles memory on Deployments. Not StatefulSets, not CPU, not disks.
* `metrics-server` missing: crash and OOM detection still work, but no fix is ever reported as verified.
