# Networks and subnets

One Core installation provides one local EVPN fabric. Create a network with
`POST /v1/network/networks/` and `{"name":"application","project_id":"<PROJECT_ID>"}`. The default driver is
`ovs_evpn`. Address ranges belong to subnets.

## Local subnet

`POST /v1/network/subnets/`

```json
{"network":"<NETWORK_ID>","cidr":"10.80.0.0/24"}
```

Omit `connection` or set it to null to use all compatible local hypervisors.
Adding a host requires no subnet update. Flat bridges remain local.

## Cloud subnet

For [OpenStack](onprem-openstack.md) or [remote Core](core-multicloud.md), add
a subnet to the same network with a connection UUID and a non-overlapping IPv4
range. The subnet's `network`, `cidr` and `connection` are immutable.

```json
{"network":"<NETWORK_ID>","cidr":"10.81.0.0/25","connection":"<CLOUD_ID>"}
```

Subnets on one connection share one provider network. OpenStack uses a Neutron
router. Remote Core uses its local fabric. Core manages OpenVPN gateways between
different connections. Before adding a second site, configure `gateway` on local
subnets and `network_defaults` on the cloud connection. Subnet overrides take
priority. Cloud subnet creation and gateway changes require the corresponding
`compute.hypervisor` permission.

Network `connectivity` defaults to TCP/443 and MTU 1380. Set this immutable
policy at network creation.

## Workload placement

A NodeSet selects the logical network:

```json
{
  "default_network": {
    "network": "<NETWORK_ID>"
  },
  "placement": {
    "kind": "anti-affinity",
    "scope": "site"
  }
}
```

The scheduler jointly selects an ACTIVE subnet and an eligible hypervisor,
then creates its primary port. Hypervisor `site` is an optional failure-domain
label; without it the hypervisor UUID is the domain. Several physical
hypervisors may share a site. Subnets do not duplicate this label.

For VPN-connected subnets, scheduling also requires an ACTIVE link. During
gateway replacement, new placements wait for the agent to acknowledge the
new gateway generation. Existing nodes stay in place.

`placement.kind` is `anti-affinity` (required separation) or
`soft-anti-affinity` (prefer separation); `scope` is `site` or `pool`.
Logical-network NodeSets default to soft anti-affinity across sites. Hard
anti-affinity leaves replicas pending when domains are exhausted.
Adding capacity does not migrate existing nodes.

For `disk_spec.kind: "disks"`, omitted `ephemeral` defaults to `false` if
the network includes cloud subnets. Explicit disk policies are preserved.
Security groups control traffic; remote-group rules across the network use
observed member IPs. Explicit workload IPs and automatic floating-IP allocation
are unavailable with logical-network placement. Configure public entry points
separately.

## Observe and remove

`GET /v1/network/subnets/?network=<NETWORK_ID>` returns members with their logical
`network`, `connection`, `cidr`, `status` and `error`.

Delete a member through `DELETE /v1/network/subnets/<SUBNET_ID>`. Cleanup is
asynchronous; failures retain DELETING records for retry. Workloads, user address
reservations and foreign links block removal. Network deletion uses the same
cleanup and is refused while Nodes or NodeSets reference it. Manage generated
backing resources through the logical network and subnet.

## CLI

```sh
exordos network subnets update "$ONPREM_SUBNET_ID" --gateway-file gateway.json
exordos network subnets add --name application-cloud --project-id "$PROJECT_ID" \
  --network "$NETWORK_ID" --connection "$CLOUD_ID" --cidr 10.81.0.0/25
exordos compute sets add --project-id "$PROJECT_ID" --image "$IMAGE" \
  --network "$NETWORK_ID" --durable --replicas 2 \
  --placement-kind anti-affinity --placement-scope site
```
