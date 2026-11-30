# SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
# SPDX-License-Identifier: Apache-2.0
"""Known pre-B0 descriptor mismatches retained only for historical bundles."""

from typing import Final, Mapping

LEGACY_DESCRIPTOR_MISMATCHES: Final[Mapping[str, Mapping[str, str]]] = {
    "dsp.highpass80.v0": {
        "sealed_provider_digest": "sha256:6fcf3621a8d31ba6fe1eaed191ca4dcf71987718dd135b773925092dbac1219f",
        "driver_descriptor_digest": "sha256:d664ddc7977b5ff193e184b12dca48f3923675e8a7f0d4feb79781b0ca7c77e3",
    },
    "speex.ns.v0": {
        "sealed_provider_digest": "sha256:e8f9fdb91181f5ba68477028ffc55dfb0c5c06d2876bc8668a48c57f62297888",
        "driver_descriptor_digest": "sha256:8dcfbd3ca87ae85f0c1d6390ede34b62b5a44461bef65d52c7bf0cf5c303b733",
    },
}
