/* SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
 * SPDX-License-Identifier: Apache-2.0
 */
/*
 * Bench-owned wrapper around the pinned audio-sdk classical Wiener reference.
 *
 * The DSP is compiled verbatim from the installed SDK package evidence copy
 * (``share/audio-sdk/source/docs/task-evidence/classical-wiener-denoising/
 * provider/wiener_provider.c``). Only the export names differ: the SDK ships
 * ``wiener_register`` while the benchmark candidate-loader contract expects
 * ``audio_bench_provider_table_v0`` / ``audio_bench_provider_descriptor_v0``.
 * No DSP constant, descriptor field or config value is modified here; the
 * descriptor is regenerated from the pinned file digests at configure time.
 */
#include "wiener_provider.c"

const as_provider_table_v0 *audio_bench_provider_table_v0(void) {
    static const as_provider_table_v0 table = {
        (uint32_t)sizeof(as_provider_table_v0), AS_ABI_MAJOR, AS_ABI_MINOR,
        wiener_create, wiener_process, wiener_reset, wiener_drain,
        wiener_destroy, {0, 0, 0, 0}};
    return &table;
}

const char *audio_bench_provider_descriptor_v0(uint32_t *length) {
    *length = (uint32_t)(sizeof(kDescriptor) - 1u);
    return kDescriptor;
}
