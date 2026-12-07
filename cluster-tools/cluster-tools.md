# Cluster tools (Prometheus, Grafana, CNV / descheduler, VM access)

Cluster observability, perf-analysis, and ops scripts for OpenShift / CNV,
grouped by domain: `prometheus/`, `live-migration/`, `descheduler/`, `odf/`,
`grafana/`, `node/`, `cluster-config/`, `vm/`, and the self-contained
`node-drain-reboot/`. Grafana dashboard JSON lives in
[`ocp-lab/templates/dashboard/json/`](../../ocp-lab/templates/dashboard/json/)
(canonical copy).

## Contents

- [Persist your JSON dashboard in Dittybopper (provisioning to dittybopper)](#persist-your-json-dashboard-in-dittybopper-provisioning-to-dittybopper)
- [Run Prometheus queries](#prom-query)
- [VM dirty rate (libvirt vs KubeVirt)](#vm-dirty-rate-libvirt-vs-kubevirt)
- [Summarize migration stats](#migration-statspy)
- [Compute Euclidean distance](#compute_euclidean_distancepy)
- [Troubleshooting](#troubleshooting)
- [Appendix](#appendix)

## Persist your JSON dashboard in Dittybopper (provisioning to dittybopper)

Use the **provisioning script** below to persist dashboard JSON across pod restarts, or skip to [Prerequisites](#prerequisites) in the appendix for **manual** setup and troubleshooting.

**Single dashboard (default namespace `dittybopper`):**

```bash
./cluster-tools/grafana/provision-grafana-dashboards.sh \
  ../ocp-lab/templates/dashboard/json/descheduler_cnv.json
```

**Usage:** `[namespace] [dashboard1.json [dashboard2.json ...]]` — namespace is optional (default `dittybopper`); the first argument is only treated as a namespace if it does **not** end in `.json`.

### VM dirty rate (libvirt vs KubeVirt)

QEMU **calc-dirty-rate** / **query-dirty-rate** (dirty-bitmap mode), printed as MB/s.

| Script | Use when |
|--------|----------|
| [`live-migration/kvm-dirty-rate.sh`](live-migration/kvm-dirty-rate.sh) | VM runs on **local libvirt** (`virsh` + sudo on the host). Set `VM` to the guest name. |
| [`live-migration/kubevirt-dirty-rate.sh`](live-migration/kubevirt-dirty-rate.sh) | VM is a **KubeVirt VMI**: finds the **virt-launcher** pod, runs `virsh` in container `compute`. |

```bash
# KubeVirt (needs oc/kubectl, jq, Running VMI). Arg is VMI name (oc get vmi) or virt-launcher pod name.
./live-migration/kubevirt-dirty-rate.sh -n my-namespace my-vmi-name
./live-migration/kubevirt-dirty-rate.sh -n my-namespace virt-launcher-my-vmi-name-xxxxx

# Optional: CALC_TIME=2 SAMPLE_GAP=2 ./live-migration/kubevirt-dirty-rate.sh -n ns vmi
```

### `prom-query`

Runs queries through the Prometheus pod in `openshift-monitoring` (configurable).

```bash
# All queries in a YAML file → CSV under csv-data/ next to the YAML
./prometheus/prom-query prometheus/queries/prom-queries.yaml

# One named query
./prometheus/prom-query prometheus/queries/prom-queries.yaml memory-per-worker

# List query names
./prometheus/prom-query prometheus/queries/prom-queries.yaml -l

# Inline PromQL to stdout
./prometheus/prom-query -s 1h -e now -S 5m 'up{job="kubelet"}'
```

### `migration-stats.py`

```bash
# Default: summary only (all namespaces)
python3 live-migration/migration-stats.py

# CSV listing (type, workload, vmim name, seconds)
python3 live-migration/migration-stats.py --csv
python3 live-migration/migration-stats.py --namespace my-ns --output out.csv

# Eviction counts: summary on stderr (buckets + total); per-VMI CSV only with --output
python3 live-migration/migration-stats.py --eviction-counts
python3 live-migration/migration-stats.py --eviction-counts --namespace my-ns --output evictions.csv

# Time range filtering (UTC; overlap with VMIM Pending→Succeeded; open-ended if one side omitted)
python3 live-migration/migration-stats.py --csv --start 2026-03-19T10:00:00Z --end 2026-03-19T11:00:00Z
python3 live-migration/migration-stats.py --csv --start '2026-02-19 17:28:51' --end '2026-02-19 18:00:00'
python3 live-migration/migration-stats.py --summary --start 2026-03-19T10:00:00Z
python3 live-migration/migration-stats.py --eviction-counts --start 2026-03-19T10:00:00Z --end 2026-03-19T11:00:00Z
```

Run the cluster-tools unit tests from repo root:

```bash
pip install -r cluster-tools/prometheus/tests/requirements.txt   # PyYAML for prom-query tests
python3 -m unittest discover -s cluster-tools/prometheus/tests -v
python3 -m unittest discover -s cluster-tools/live-migration/tests -v
```

The collector + dashboard tests live with their code under
[`workload-hub/tests/`](../workload-hub/tests/) (see
[`workload-hub/docs/workload-hub.md`](../workload-hub/docs/workload-hub.md)):

```bash
python3 -m unittest discover -s workload-hub/tests -v
node --test workload-hub/tests/test_dashboard_lib.js
```

### `compute_euclidean_distance.py`

After generating the expected per-worker and avg CSVs with `prom-query`, run from repo root:

```bash
python3 descheduler/compute_euclidean_distance.py
```

---

## Query definitions (`prometheus/queries/`)

| File | Description |
|------|-------------|
| [`prometheus/queries/prom-queries.yaml`](prometheus/queries/prom-queries.yaml) | Named **PromQL** queries (memory/CPU per worker, averages, descheduler-style signals). Use with `prom-query`. |
| [`prometheus/queries/prom-queries-descheduler-counts.yaml`](prometheus/queries/prom-queries-descheduler-counts.yaml) | Queries that **count** nodes above thresholds using **descheduler recording rule** series (`descheduler:*`). Requires those rules in the cluster. |
| [`prometheus/queries/desched-rules.yaml`](prometheus/queries/desched-rules.yaml) | Reference export of **PrometheusRule** `descheduler-rules` (OpenShift kube-descheduler-operator): recording rules for utilization, pressure, deviations, ideal-point distance, etc. Pair with `prom-queries-descheduler-counts.yaml` and dashboards. |

YAML format for `prom-query` (abbreviated):

```yaml
defaults:
  start: "2026-02-24 19:10:37"
  end: "2026-02-24 19:20:25"
  step: 5s
  threshold: 0.1 # optional; use ${threshold} in query and description strings

my-query-name:
  description: "Human-readable label"
  query: |
    promql_here
```

CSVs are written under `csv-data/` beside the YAML file (one file per query name).

---

## Appendix

### Grafana provisioning

#### What provisioning does (overview)

Dittybopper often does not mount ConfigMaps labeled `grafana_dashboard=1` by default. The script:

1. Creates a **dashboard provider** ConfigMap (`grafana-dashboards-provider`).
2. Creates **`grafana-dashboards-default`** with your JSON file(s).
3. **Patches** the dittybopper deployment to mount both into the Grafana container and rolls out.

### Prerequisites

- `oc` logged into the cluster
- Dittybopper (Grafana) deployed (this doc uses namespace `dittybopper`; adjust if yours differs)
- Dashboard JSON from [`ocp-lab/templates/dashboard/json/`](../../ocp-lab/templates/dashboard/json/) (e.g. `descheduler_cnv.json`) or exported from Grafana

### Step 1: Dashboard provider ConfigMap

```bash
oc apply -f - << 'EOF'
apiVersion: v1
kind: ConfigMap
metadata:
  name: grafana-dashboards-provider
  namespace: dittybopper
data:
  dashboards.yaml: |
    apiVersion: 1
    providers:
      - name: 'default'
        orgId: 1
        folder: ''
        type: file
        options:
          path: /etc/grafana/provisioning/dashboards/default
EOF
```

### Step 2: Dashboard ConfigMap

Export from Grafana (**Share** → **Export**) if needed, then:

```bash
oc create configmap grafana-dashboards-default \
  --from-file=descheduler_cnv.json=../ocp-lab/templates/dashboard/json/descheduler_cnv.json \
  -n dittybopper
```

Multiple files: add more `--from-file=...` arguments. Optional label:

```bash
oc label configmap grafana-dashboards-default grafana_dashboard=1 -n dittybopper
```

### Step 3: Mount volumes on dittybopper

**Provider:**

```bash
oc set volume deployment/dittybopper -n dittybopper \
  --add \
  --name=grafana-dashboards-provider \
  --type=configmap \
  --configmap-name=grafana-dashboards-provider \
  --mount-path=/etc/grafana/provisioning/dashboards \
  -c dittybopper
```

**Dashboards:**

```bash
oc set volume deployment/dittybopper -n dittybopper \
  --add \
  --name=grafana-dashboards-default \
  --type=configmap \
  --configmap-name=grafana-dashboards-default \
  --mount-path=/etc/grafana/provisioning/dashboards/default \
  -c dittybopper
```

```bash
oc rollout status deployment/dittybopper -n dittybopper --timeout=120s
```

### Step 4: Verify

Open Grafana → **Dashboards**. After pod restart, dashboards should still appear if mounts are correct:

```bash
oc rollout restart deployment/dittybopper -n dittybopper
oc rollout status deployment/dittybopper -n dittybopper --timeout=120s
```

```bash
oc exec -n dittybopper deployment/dittybopper -c dittybopper -- \
  ls -la /etc/grafana/provisioning/dashboards/default/
```

### Adding more dashboards

- **Script:** Re-run with **all** JSON files you want in one ConfigMap (script replaces `grafana-dashboards-default`).
- **Manual:** Add keys to the ConfigMap and restart the deployment.

### Troubleshooting

- **Dashboard missing:** Validate JSON; check Grafana logs:  
  `oc logs -n dittybopper deployment/dittybopper -c dittybopper --tail=100`
- **Dashboard disappears:** Ensure both provider and dashboard volumes are on the deployment:  
  `oc get deployment dittybopper -n dittybopper -o jsonpath='{.spec.template.spec.volumes[*].name}'`
- **Wrong namespace:** Replace `dittybopper` everywhere with your Grafana namespace.
