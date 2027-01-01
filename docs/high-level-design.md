# High-Level Design

This page explains how ops-dras works today (`v0.2.4`) and what is planned
through `v0.4.0`. The [roadmap](ROADMAP.md) lists the scope of each release.

| | Available in `v0.2.4` | Planned |
| --- | --- | --- |
| Backup | Cinder volumes, started by hand | Schedules and retention (`v0.3.0`) |
| Recovery | One volume at a time, to the same cluster or another one | A whole boot-from-volume VM with its root and data disks (`v0.4.0`) |
| Proof of recovery | Cinder reports the restored volume and the backup as available | A boot drill on an isolated network, with recorded durations (`v0.4.0`) |
| Failure reporting | Tasks page | Webhook, Slack, or email alerts (`v0.3.0`) |
| TLS | Private CA added by hand, HTTPS proxy set up by the operator | Permanent private CA support and an HTTPS template (`v0.3.0`) |

## Components today

<img src="diagrams/architecture.svg" alt="Architecture: the operator's browser talks to the web app over HTTP. The web app and the worker share PostgreSQL. The web app reads inventory from OpenStack and runs checks there, and the worker runs backups and restores through Keystone and Cinder.">

- The **web app** checks access, reads inventory, and saves tasks.
- **PostgreSQL** keeps users, encrypted cluster settings, the task queue, and the
  audit log.
- **One worker** runs one task at a time and saves its stage, so an accepted
  restore goes back to being monitored after a restart.
- **Volume data never passes through ops-dras.** Cinder moves it to and from its
  backup storage.

## Current workflow

<img src="diagrams/workflow-current.svg" alt="Current workflow: the operator picks a volume, ops-dras queues an Automatic, Full, or Incremental backup, and Cinder stores it. The backup becomes a recovery point. The operator picks a destination cluster and a new or existing volume. On the same cluster, Cinder restores the volume directly. For another cluster, the backup record is transferred first, and both clusters need compatible backup storage. The task ends with the volume ready, or needs attention when it failed or the result is unknown. Creating and starting a VM from the volume happens outside ops-dras.">

Restoring to another cluster transfers the backup record, not the data. Both
Cinder services must use the same or a compatible backup backend. This also
applies to the planned VM recovery.

[Operations and Protection](operations.md#backup-and-restore-details) has the
detailed backup and restore flows.

## Target workflow

None of the dashed steps are available yet.

<img src="diagrams/workflow-target.svg" alt="Target workflow. In v0.3.0, a schedule starts volume backups, retention prunes them by age or count, and failures send an alert by webhook, Slack, or email. In v0.4.0, the operator picks a recovery point with root and data disks and maps the flavor, network, port, and security group. ops-dras validates quota, mappings, and backup storage, and stops before creating anything if there is an issue. It then restores the root disk and the data disks, prepares security groups and ports, creates the VM from the root volume, and attaches the data disks. The rebuilt VM is SHUTOFF with no floating IP. A boot drill runs only if the operator approves it and sets a time limit: the VM boots on an isolated network, ops-dras reports the boot result and duration, and then cleans up only the drill resources. Backing up volumes is the only step that works today.">

### Protect (v0.3.0)

- A schedule creates one backup per volume for each scheduled time, even if the
  schedule is processed twice.
- Retention removes only backups created by its own policy. It keeps manual
  backups and any parent that a remaining incremental backup needs.
- An alert carries the task ID and a reason that is safe to share. A failed alert
  does not change the task result.

### Rebuild the VM (v0.4.0)

1. **Pick** a recovery point that covers the root disk and every data disk. Each
   disk shows its backup time, because the disks may not be from the same moment.
2. **Map** the destination flavor, availability zone, keypair, networks, subnets,
   ports, and security groups. Differences in security group rules are shown for
   review.
3. **Validate** quota, disk coverage, mappings, and access to compatible backup
   storage. Any issue stops the run before anything is created.
4. **Restore** the root volume, then the data volumes.
5. **Create** the security groups and ports, then the VM from its root volume, and
   attach the data disks in order.
6. **Check** disks, ports, security groups, and power state. The run succeeds only
   when the VM is `SHUTOFF` with no floating IP.

Creating a server can start it. It must therefore be isolated from the moment it
is created and stopped before the run ends. If the environment cannot meet that
rule, validation blocks the run.

ops-dras saves each destination resource ID. After a restart it continues with
the same resources. If it cannot tell whether a request succeeded, it stops and
asks the operator to check instead of creating a second VM.

### Boot drill (v0.4.0)

- A drill is separate from recovery and needs its own approval.
- The VM boots only on an isolated network. Production traffic does not change.
- The operator sets a time limit. When it is reached, the VM is stopped and the
  report says the drill did not finish.
- The report lists the time to rebuild the VM and the time to boot separately. A
  service check that was not run is shown as not tested.
- Cleanup removes only resources created by the drill and lists anything left
  behind.

## Outside the v0.4.0 scope

Ephemeral disks, moving floating IPs, switching production traffic, and automatic
failover are not included. Backups of attached volumes do not pause applications.

See [Long-term direction](ROADMAP.md#long-term-direction) for ideas beyond
`v0.4.0`.
