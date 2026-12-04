# Core notification delivery

Install `notification_delivery` and a provider that sets its enabled flag and
endpoint, then install `core_notification_sender`. The sender configures the
Core event mapping and endpoint without installing Notification or mailaas.
It does not provision credentials. A remote delivery integration must supply a
token accepted by its Notification service and provide the event types and
matching templates there.

For local email delivery, install `notification_email`, then install
`core_notification_email` after `core_notification_sender`. The local email
integration provisions the event types, templates, service identity and token.

The sender configuration resources were previously owned by
`core_notification_email`. Moving their ownership on an existing installation
has not been validated. Do not update an existing installation in place until a
migration has been tested on a copy, including config deletion and recreation,
service restarts, and queued event delivery.
