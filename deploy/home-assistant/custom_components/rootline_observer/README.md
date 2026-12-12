# ROOTLINE Home Assistant transport and observation

The existing authenticated `rootline_observer/snapshot` and
`rootline_observer/query` operations remain read-only. Keys and endpoint
configuration remain private to Home Assistant. Snapshot also advertises the
command contract and whether its durable ledger is available, so installation
can be checked without operating equipment.

`rootline_observer/command` is transport only. It accepts exactly a configured
device, commissioned channel, `ON` or `OFF`, attempt identity and a request
validity interval of at most sixty seconds. The commissioned command channels
are 1–4 on `100204e9bc`, 1–2 on `100204d497`, and 1 on `1002851416`. It accepts
no URL, plaintext parameters, service name or arbitrary payload. ROOTLINE's
backend retains all scheduling, operating limits and execution ownership.

The default native adapter persists an attempt before network I/O, sends one encrypted LAN
request with a five-second timeout and no redirects, and records its result.
Duplicates return the original result; an interrupted consumed attempt remains
unknown and is never resent. A bounded journal and durable issuance floor
prevent pruned old attempts from becoming executable again. Only an exact
integer `error: 0` response from that request qualifies as controller acceptance;
any returned identity or sequence must match. This is not physical-contact,
flow, dose or continuous-running proof.

Controller connectivity is reported independently of output state. An ACK-only
getState response with an exact request echo and device sequence can anchor
sequence recovery. It leaves outputs Unknown until a subsequent decrypted raw
device report arrives after the anchor at an equal or newer sequence. Anchors
expire after sixty seconds and cannot survive restart. Cached discovery or MQTT
state is never used to seed this observation. SONOFF LAN encryption is not
authenticated and does not provide a cryptographic boot-generation guarantee.

Command-ledger failure disables commands without removing read-only observation
APIs. The backend owns unresolved OFF retries, including their five-minute
cadence after the initial three attempts; this component never autonomously
starts or repeats a programme. Existing snapshot/query response fields and
their original state-observation meaning are preserved.

## Selected maintained SonoffLAN session

The optional `sonoff_cloud` transport reuses the already enrolled SonoffLAN
**v3.13.3**, commit `3f329db36477fcc6ebc148db7b35e1187c20097d`, inside Home
Assistant. It bundles no vendor client, opens no account session and copies no
add-on credentials. Enroll normally through Sonoff's Home Assistant config flow
and select **cloud** mode. The exact selected entry must be loaded and its
cloud socket and device must be online. Normal same-account token renewal is
allowed; a changed account/region, entry, registry or socket cannot complete an
in-flight proof. An account change requires explicit reconciliation.

Selection is explicit and must agree on both sides. In the existing private
`rootline_observer` configuration, add `command_transport: sonoff_cloud` and
`sonoff_entry_id` naming that existing entry. The backend uses
`ROOTLINE_HOME_ASSISTANT_COMMAND_TRANSPORT=sonoff_cloud`, the same
`ROOTLINE_HOME_ASSISTANT_SONOFF_ENTRY_ID`, and
`ROOTLINE_HOME_ASSISTANT_COMMAND_PATH=native`. That last value selects the
existing `/command` operation; the explicitly configured transport determines
its implementation. `mqtt_reported` cannot be mixed with this selection.
Without these selections the existing native/MQTT behavior is unchanged. There
is no automatic fallback or hidden change to a saved operating setting.

The same durable command ledger, per-device locks, issuance floors and existing
MQTT cross-ledger fences apply. One fixed switch request must receive its exact
integer-zero acknowledgement, then a distinct empty-parameter query must return
explicit matching device/channel state with the exact query sequence and
integer-zero error. Unsolicited updates, requested-state echoes, ACK-only replies,
retained/cache state, offline/malformed replies and late replies do not confirm.
Both exchanges share the existing five-second budget and original request expiry.
The pinned vendor throttle is awaited before the final send guard. Socket and
network uncertainty still exists; interrupted consumed attempts are not resent.

Read-only queries use the same maintained session. Only a matched provider reply
supplies snapshot state, with its original receive clocks and at most sixty
seconds of freshness; it is not independent physical-contact or flow proof.
Querying never sends `ON`/`OFF`, changes a programme, or clears an owned duty.
The backend binds Sonoff entities only within the selected platform/entry, while
unchanged MQTT names and bindings remain available. Duplicate matches within
the selected scope fail closed.

Keep the existing add-on and entities for rollback. Deploy compatible backend
binding before enrollment can introduce Sonoff entities; never delete/rename
old entities or rewrite ledgers to switch modes. A rollback is a reviewed,
explicit configuration selection, not permission to repeat a consumed attempt,
clear an uncertain OFF duty or resize its original deadline.

The observer accepts only these exact Core/zeroconf runtime pairs:
`2026.8.3 / 0.150.0` and `2026.12.2 / 0.154.0`. Other or mixed pairs fail closed.
Source and synthetic API tests do not prove an installed maintained integration,
account coexistence, live provider response or unattended equipment operation;
those remain genuine commissioning checks.
