#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License")

from oslo_config import cfg

endpoint_opts = [
    cfg.StrOpt(
        "proxy_endpoint",
        default="",
        help="Encrypted metadata proxy endpoint hypervisors use",
    ),
    cfg.StrOpt(
        "gc_host",
        default="core.local.genesis-core.tech",
        help="GC host",
    ),
    cfg.StrOpt(
        "gc_boot_api",
        default="http://core.local.genesis-core.tech:11013",
        help="GC boot API",
    ),
    cfg.StrOpt(
        "kernel",
        default=None,
        help="Endpoint for Linux kernel",
    ),
]
