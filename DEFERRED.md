# Deferred review proposals

## Automatic matching after reactivation

- Review: https://github.com/openwisp/openwisp-network-topology/pull/321#discussion_r4929326661
- Verified behavior: existing device-node relationships survive deactivation. A node first seen while its device is deactivated is not matched, and activation does not retry that matching. The existing `create_device_nodes` command can retry matching for OpenVPN, WireGuard, and ZeroTier nodes.
- Concern: adding automatic recovery requires finding unmatched nodes across parser-specific identifiers and shared topologies. Scanning all unmatched organization and shared nodes after each device activation repeats work during bulk activation.
- Proposed next step: document the existing command as recovery for its supported parsers. Before adding automatic recovery, agree on whether activation should scan unmatched nodes, and how shared-topology and NetJSON matching should work. Do not remove eligibility checks to make matching appear automatic.
- Status: needs a maintainer decision if automatic recovery is required before this PR can be merged.

## Durable notification delivery during cleanup

- Review: https://github.com/openwisp/openwisp-network-topology/pull/321#discussion_r4929326623
- Verified behavior: a notification can fail after the link status has been persisted. The current change isolates and logs notification failures so a failed broadcast does not suppress the status signal or stop later links.
- Existing recovery: `Link.send_status_changed_signal()` can resend a status notification independently of whether the link is already down.
- Deferred proposal: tracking undelivered notifications persistently and automatically replaying them would introduce delivery state, retry rules, and duplicate-delivery handling. No current requirement establishes that durable delivery guarantee.
- Status: keep the bounded error-isolation fix. Revisit persistent replay only if the maintainer requires that guarantee.
