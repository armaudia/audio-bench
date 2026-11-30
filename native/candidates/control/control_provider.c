/* SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
 * SPDX-License-Identifier: Apache-2.0
 */
/*
 * Bench-owned noisy control: a bit-exact passthrough provider.
 *
 * The control is deliberately not one of the SDK built-ins and not the synthetic
 * test fixture: it is a first-party candidate plugin so the VoiceBank noise
 * baseline travels through exactly the same plugin, collector and scoring path
 * as every other candidate.
 */
#include <audio_sdk/provider_v0.h>

#include <stdlib.h>
#include <string.h>

#include "control_descriptor.h"

static as_status_v0 AS_CALL control_create(const as_create_config_v0 *config,
                                           void **out, as_error_v0 *error) {
    (void)config;
    (void)error;
    *out = malloc(1);
    return *out != NULL ? AS_OK : AS_RESOURCE_EXHAUSTED;
}

static as_status_v0 AS_CALL control_process(void *opaque, const as_frame_v0 *frame,
                                            const as_output_v0 *output,
                                            as_result_v0 *result) {
    (void)opaque;
    if (frame == NULL || output == NULL || result == NULL || output->samples == NULL)
        return AS_INVALID_ARGUMENT;
    if (frame->input_valid_count > AS_FRAME_SAMPLES || output->capacity < AS_FRAME_SAMPLES)
        return AS_RESOURCE_EXHAUSTED;
    if (frame->input_valid_count > 0u && frame->input == NULL) return AS_INVALID_ARGUMENT;
    /* The v0 session contract requires exactly one full frame out. A final partial
     * input is zero-padded outside the valid range; valid_count keeps the true span. */
    for (uint32_t index = 0u; index < frame->input_valid_count; ++index)
        output->samples[index] = frame->input[index];
    for (uint32_t index = frame->input_valid_count; index < AS_FRAME_SAMPLES; ++index)
        output->samples[index] = 0.0f;
    as_result_v0_init(result);
    result->status = AS_OK;
    result->consumed_count = frame->input_count;
    result->produced_count = AS_FRAME_SAMPLES;
    result->valid_offset = 0u;
    result->valid_count = frame->input_valid_count;
    result->epoch = frame->epoch;
    result->source_first_sample = frame->first_input_sample;
    return AS_OK;
}

static as_status_v0 AS_CALL control_reset(void *opaque, uint64_t epoch,
                                          int64_t first_input_sample,
                                          as_error_v0 *error) {
    (void)opaque;
    (void)epoch;
    (void)first_input_sample;
    (void)error;
    return AS_OK;
}

static as_status_v0 AS_CALL control_drain(void *opaque, const as_output_v0 *output,
                                          as_result_v0 *result) {
    (void)opaque;
    (void)output;
    as_result_v0_init(result);
    result->status = AS_END_OF_STREAM;
    return AS_END_OF_STREAM;
}

static void AS_CALL control_destroy(void *opaque) { free(opaque); }

const as_provider_table_v0 *audio_bench_provider_table_v0(void) {
    static const as_provider_table_v0 table = {
        (uint32_t)sizeof(as_provider_table_v0), AS_ABI_MAJOR, AS_ABI_MINOR,
        control_create, control_process, control_reset, control_drain,
        control_destroy, {0, 0, 0, 0}};
    return &table;
}

const char *audio_bench_provider_descriptor_v0(uint32_t *length) {
    *length = (uint32_t)(sizeof(kControlDescriptor) - 1u);
    return kControlDescriptor;
}
