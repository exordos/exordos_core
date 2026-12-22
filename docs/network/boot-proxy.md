# Boot metadata proxy

Keep the direct PXE listener on an isolated Boot network. Restrict guest
source IP and MAC addresses at the switch. The direct listener relies on
the port mapping and the local ISC lease file for initial provisioning.

For encrypted relay requests from hypervisors, set these options in the
Boot API configuration and restart the service. Replace the example
management IP with a local address reachable from the hypervisors.

```ini
[boot_api]
proxy_bind_host = 192.0.2.10
proxy_bind_port = 11015
proxy_endpoint = http://192.0.2.10:11015
dhcp_leases_file = /var/lib/dhcp/dhcpd.leases
```

Leave `proxy_bind_host` unset for direct PXE only. The proxy worker needs
write access to `/var/lib/exordos/boot-api-delegations` for replay protection.

## First boot of a physical server

Before inventory creates a port, register the Boot NIC and the UUID used
by the server's agent under `[boot_api]` and restart the Boot API.

```ini
hw_enrollment = 525400010203:af28c836-54c5-4926-b7b7-65a670477d89
```

Use lowercase MACs without separators and separate entries with commas.
The mapping requires an active ISC lease in the discovery range on the
isolated Boot network. Enforce source IP and MAC bindings at the switch.
A stored port takes precedence. Remove the entry and restart the service
once the port exists, before decommissioning or reusing the NIC.
