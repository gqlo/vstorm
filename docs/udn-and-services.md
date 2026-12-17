# UDN and VM Services

## UDN L2 networking

`--udn-l2[=CIDR]` enables Layer 2 primary UserDefinedNetwork (OVN) per namespace: namespaces are labeled for primary UDN, a `UserDefinedNetwork` CR is created, and VMs use `l2bridge` instead of default masquerade networking. Omit the CIDR to use the default subnet `10.132.10.0/16`; pass a CIDR (e.g. `--udn-l2=10.200.0.0/16`) to override.

## VM Service

`--service[=TYPE[:PORT[:TARGET_PORT]]]` creates a Kubernetes Service per namespace that load-balances TCP traffic across all VM pods with the batch basename (`kubevirt.io/domain` selector). Works with or without `--udn-l2`.

| Form | Meaning |
|---|---|
| `--service` | NodePort, service port 22, VM targetPort 22 |
| `--service=clusterip` | ClusterIP, port 22 |
| `--service=nodeport:8080` | NodePort, port and targetPort both 8080 |
| `--service=nodeport:22:2222` | NodePort, service port 22, VM targetPort 2222 |

NodePort values are auto-allocated from 32222 upward (one per namespace). OVN load-balances connections across running VM pods in each namespace.

## Examples

```bash
# 1. Layer 2 primary UDN + NodePort (default subnet 10.132.10.0/16)
vstorm --udn-l2 --service --vms=10 --namespaces=2

# 2. UDN with custom subnet CIDR
vstorm --udn-l2=10.200.0.0/16 --service --vms=10 --namespaces=2

# 3. UDN + container disk + NodePort
vstorm --udn-l2 --service --containerdisk --vms=6 --namespaces=3
# ssh -o PubkeyAuthentication=no root@<node-ip> -p <node-port>  (password: password)

# 4. UDN + ClusterIP (access via pod network from a debug pod)
vstorm --udn-l2 --service=clusterip --vms=20 --namespaces=4
# oc -n <batch-id>-ns-1 run -it --rm ssh-debug --image=quay.io/rh_ee_lguoqing/nettools-fedora:latest --restart=Never -- bash
# ssh -o PubkeyAuthentication=no root@svc-clusterip-<batch-id>.<batch-id>-ns-1.svc.cluster.local  (password: password)

# 5. UDN + NodePort with custom service port
vstorm --udn-l2 --service=nodeport:8080 --vms=10 --namespaces=2

# 6. UDN + NodePort with custom target port
vstorm --udn-l2 --service=nodeport:22:2222 --vms=10 --namespaces=2

# 7. VM Service without UDN
vstorm --service --containerdisk --vms=6 --namespaces=3
```
