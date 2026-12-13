# Exordos Core architecture

## From desired state to actual state

Core records what a user or an element wants in a control plane model.
A builder translates an instance of that model into target resources.
When placement is needed, a scheduler assigns a target to an agent.
The agent uses a driver to apply the target and report actual state.
The builder uses that feedback to update the instance and its dependent resources.

**The SDK identifies which resources need reconciliation and invokes handlers
only for those resources.** The Universal Builder runs in iterations. When one
instance changes, domain logic should run only for that instance and the
dependent resources affected by the change. Scanning every instance on each
iteration defeats this design even if the worker writes only changed data.

For the path from a manifest to a target resource, see the
[Core developer guide](docs/core-developer-guide/core-guide.md).

## Choose a worker before implementing it

For a new or existing non-API service, trace one change through the model, worker,
and tests. Identify who owns each field, what signals a change, and how the worker
finds the affected instances. Read the relevant SDK guides below before coding.
Check signatures and defaults against the version in [uv.lock](uv.lock).
The links below refer to SDK 3.10.0.

| Responsibility | Starting point |
| --- | --- |
| Build resources from an instance | Study [Universal Builder][ub] and compare both specializations below before choosing `UniversalBuilderService`. |
| Manage Core infrastructure such as nodes and sets | Study [CoreInfraBuilder][infra]. See how [NodeSet](exordos_core/compute/builders/node_set.py) uses `create_infra` and `actualize_infra`. |
| Build service objects on top of infrastructure | Study [PaaSBuilder][paas]. Check how changes to a master instance and feedback from the data plane affect its objects. |
| Assign targets to agents | Evaluate [Universal Scheduler][scheduler] first. Check whether [placement by capability][placement] meets the requirements. Identify any missing placement constraint before writing a scheduler. |
| Apply targets or observe the data plane | Study [Universal Agent][ua] and the relevant driver guide. Implement resource operations in a capability driver and observation of facts in a fact driver. |
| Run other background work | Use `BasicService` for a distinct task such as [token renewal](exordos_core/iam/service.py). Avoid moving a second reconciliation loop into a separate service. |

## Choose the unit of reconciliation

Start with the smallest set of data that must change together. Compare two designs.

- **Aggregate related data** when the consumer needs a consistent snapshot.
  In [DBaaS][db], `PGInstanceBuilder` assembles users and databases for one
  PostgreSQL instance. Explain how a change to a child makes its parent eligible
  for an update. Rebuilding every parent to discover that change defeats the design.
- **Separate independent lifecycles** when objects can change or retry independently.
  Compute has separate [node](exordos_core/compute/builders/node.py) and
  [volume](exordos_core/compute/builders/volume.py) builders. A volume tracks
  `pool_volume` by UUID via `get_tracked_resources` and reacts in
  `actualize_instance_with_outdated_tracked`. Readiness dependencies determine
  when work can proceed. Tracking determines which changes require a reaction.

Choose based on the cost of rebuilding one aggregate, how many dependents each
change affects, and whether the objects must be applied together. Check creation,
updates, and removal of links. A dependency on existing members alone cannot
signal the arrival of the first member of an empty set.

### Example from [PR #731][pr]

Scaling a NodeSet from one node to two should bring its services and configs
to the new node. The original implementation added a pass that ran even
when membership stayed the same.

```python
def _model_iteration(self) -> None:
    super()._model_iteration()
    try:
        self._sync_node_set_membership()
    except Exception:
        LOG.exception("Error syncing NodeSet membership")
```

A pass over all sets after the SDK loop pays the cost of reading and comparing
every membership on every tick. Moving it to `prepare_iteration`, running it
less often, or skipping unchanged writes leaves the same scaling problem.

Config and Service now declare a dependency on their NodeSet through
`get_tracked_resources()`. The target describes where to deploy. The model
that reacts to changes declares the subscription. When changing a binding,
check that a delivered dependency event still matches the current target.
The old subscription can remain in effect while the new target is unready.

SDK 3.10.0 passes the loaded NodeSet to both
`can_actualize_instance_with_outdated_tracked` and
`actualize_instance_derivatives_with_outdated_tracked`. Config and Service use
the first hook to verify the full membership and wait for all agents to register.
Returning `False` keeps the dependency change pending. The second hook uses the
same NodeSet to build derivatives without a second lookup or a temporary field
on the model.

Ordinary updates use different hooks. For Config and Service, readiness is
checked before the update and again against the members used to build derivatives.
If the target becomes unready between the two checks, the builder raises an
exception inside the SDK's savepoint so the attempt rolls back and can be
retried.

When introducing a subscription for an existing model, account for rows
created before the change. The one-time migration for Config and Service
makes existing NodeSet bindings eligible for a regular builder update, which
registers the dependency.

## Confirm the current desired state

A data-plane resource can still report `ACTIVE` for a previous version.
Check that it has applied the current desired fields before marking the owning
instance active. Config's `Render.is_applied_by()` checks the reported status
and explicitly compares the expected and actual render fields, including file
content and permissions. The builder can use this domain check without relying
on SDK serialization details.

## When to reconsider the design

Stop and recheck the SDK contract if a solution needs any of the following.

- An extra synchronization pass over an entity type on every iteration.
- An override of a private builder or agent method such as `_model_iteration`.
  A private helper defined in your own class is a different case.
- An override of `get_ua_all_and_target_values`. Treat this public method as
  internal. It runs during resource conversion and supplies values for both
  full and target hashes. Check `get_resource_target_fields` and
  `get_resource_ignore_fields` first. Keep queries and side effects out of conversion.

For each warning, recheck documented lifecycle hooks, driver interfaces, dependency
tracking, and both model designs above. Explain any remaining need for an override
and what happens on an idle iteration before proceeding.

**Changing the SDK is a last resort.** If existing interfaces cannot express the
required behavior, say so explicitly. Show a concrete failing scenario, the
alternatives considered in Core, and why each fails. Propose the smallest SDK
interface change that would handle the scenario and describe how to test it.
For a confirmed SDK bug, report the reproducer and expected behavior directly.

## Review checks

- After convergence, run another iteration. Check that the worker performs no
  extra per-instance queries, driver calls, or writes.
- Change one dependency with two instances present, only one of which depends on it. Assert which
  handlers run, including that the unrelated instance stays untouched.
- For membership changes, cover an empty set, first addition, removal of the
  last member, and a delayed agent becoming ready. Repeat the same input to
  check that retries do not duplicate resources.
- Change a binding while the new target is unready and verify that an event
  from the old target leaves the derivatives as they are.
- If readiness can change between validation and building, verify that a
  failed attempt rolls back and the next attempt applies the update.
- For a new subscription, verify that existing instances start reacting after
  the upgrade.

[ub]: https://github.com/exordos/gcl_sdk/blob/3.10.0/docs/universal_builder/universal_builder.md
[infra]: https://github.com/exordos/gcl_sdk/blob/3.10.0/docs/universal_builder/core_infra_builder.md
[paas]: https://github.com/exordos/gcl_sdk/blob/3.10.0/docs/universal_builder/paas_builder.md
[scheduler]: https://github.com/exordos/gcl_sdk/blob/3.10.0/docs/universal_scheduler/universal_scheduler.md
[placement]: https://github.com/exordos/gcl_sdk/blob/3.10.0/gcl_sdk/agents/universal/services/scheduler.py
[ua]: https://github.com/exordos/gcl_sdk/blob/3.10.0/docs/universal_agent/universal_agent.md
[db]: https://github.com/exordos/exordos_db/blob/master/exordos_db/paas/services/builder.py
[pr]: https://github.com/exordos/exordos_core/pull/731
