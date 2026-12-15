# VMs stuck in Provisioning: descheduler evicts CDI clone pods

Why some VMs of a batch stay `Provisioning` while others run, when the
cluster descheduler keeps killing the CDI clone pods.

Observed 2026-12-15 on a cluster with LVMS storage
(`lvms-lvm-<node>-ssd-storage`), batch `mem-tiering-lat`, 4 VMs.

## Symptom

Some VMs of a batch reach `Running`, the others stay `Provisioning` /
`READY=False`:

```text
NAMESPACE              NAME                                   AGE   STATUS         READY
mem-tiering-lat-ns-1   mem-tiering-lat-lvm-compressed-qcow-1  12m   Running        True
mem-tiering-lat-ns-1   mem-tiering-lat-lvm-compressed-qcow-2  12m   Provisioning   False
mem-tiering-lat-ns-1   mem-tiering-lat-lvm-compressed-qcow-3  12m   Running        True
mem-tiering-lat-ns-1   mem-tiering-lat-lvm-compressed-qcow-4  12m   Provisioning   False
```

The stuck VMs look like the [WFFC deadlock](wffc-base-dv-deadlock.md), but the
base DV is `Succeeded` here. The difference is the progress counter on the VM
DV: it is moving, then restarts.

| Resource | State |
|---|---|
| base DV `lvm-compressed-qcow-base` | `Succeeded` 100% |
| stuck VM DV `...-qcow-2` / `-4` | `CloneInProgress`, 17-19%, `RESTARTS` 6 |
| stuck VM PVC | `Pending` |
| `virt-launcher-...` pod | `Pending` (waits for the PVC) |
| `<uid>-source-pod` | `CrashLoopBackOff` |
| `cdi-upload-tmp-pvc-*` pod | `Running` but only seconds old, recreated repeatedly |

## Evidence

The clone is a host-assisted copy: a `source-pod` streams the base disk to a
temporary `cdi-upload-tmp-pvc-*` upload server that writes the new PVC.

1. The source pod dies at about 19% every time:

   ```text
   I1215 14:35:30.545388  prometheus.go:78] 19.50
   F1215 14:35:30.657797  clone-source.go:119] Error io: read/write on closed pipe piping to gzip
   ```

   Last state: `exitCode: 255`, `UPLOAD_BYTES=42949672960` (40Gi).

2. The upload pod is killed from outside, roughly once a minute (events in the
   VM namespace):

   ```text
   Normal  LowNodeUtilization  pod/cdi-upload-tmp-pvc-f6e1cb50-...  pod eviction from d37-h14-000-r660 node by sigs.k8s.io/descheduler
   Normal  Killing             pod/cdi-upload-tmp-pvc-f6e1cb50-...  Stopping container cdi-upload-server
   ```

   The upload pod log only ever shows `Running server on 0.0.0.0:8443`, with no
   error of its own.

3. Other causes were ruled out:
   - no OOM or `Evicted` events; upload pod limit is 4Gi memory;
   - node `d37-h14-000-r660` had `MemoryPressure`, `DiskPressure` and
     `PIDPressure` all `False`;
   - the target volume provisioned fine (`ProvisioningSucceeded`);
   - the base DV and the `-data` DVs succeeded.

4. Descheduler configuration (`KubeDescheduler/cluster` in
   `openshift-kube-descheduler-operator`, operator 5.4.4):

   ```yaml
   spec:
     mode: Automatic
     deschedulingIntervalSeconds: 60
     evictionLimits: {node: 2, total: 5}
     profiles: [KubeVirtRelieveAndMigrate]
     profileCustomizations:
       devActualUtilizationProfile: PrometheusCPUMemoryCombinedProfile
   ```

   A 60 s interval matches the eviction cadence. The `LowNodeUtilization`
   plugin (from this profile) evicted the CDI pods, which are plain pods that
   are not live-migratable.

5. VM-1 and VM-3 only succeeded because their clone finished before an
   eviction landed on their upload pod. Each retry restarts the copy from 0%,
   so a 40Gi clone that needs longer than the eviction interval may never
   complete.

## Confirm

```bash
NS=<vm-namespace>
oc get dv -n "$NS"                                  # CloneInProgress with RESTARTS > 0
oc get pod -n "$NS" | grep -E 'source-pod|cdi-upload'
oc get events -n "$NS" --sort-by=.lastTimestamp | grep -E 'descheduler|Killing'
oc get kubedescheduler cluster -n openshift-kube-descheduler-operator -o yaml
```

## Fix

1. Stop the evictions while the batch clones, by one of:
   - set `spec.mode: Predictive` on `KubeDescheduler/cluster` (dry run), or
     scale the descheduler down. The cluster may be managed by
     `virt-platform-autopilot` (label on the CR), which can revert manual
     changes;
   - exclude the namespace from descheduling, if your descheduler version
     supports namespace exclusion in the profile;
   - give the pods the eviction opt-out annotation
     `descheduler.alpha.kubernetes.io/prefer-no-eviction`. The CDI pods are
     created by CDI, so this is not easy to set on them.
2. Remove the stuck clones so they restart cleanly (they are not recoverable
   by waiting): delete the stuck VM DVs and VMs, then re-run vstorm. Re-enable
   the descheduler afterwards.
3. To avoid the problem on future runs, use a clone path that does not copy
   through pods, such as CSI snapshot clone, if the storage class supports it.

Steps 1-3 above were not applied or tested on the cluster at the time of
writing; they are the recommended actions from the diagnosis.
