# SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
# SPDX-License-Identifier: Apache-2.0
#
# Bench-owned VoiceBank candidate plugins. Both are MODULE libraries exporting the
# audio-bench candidate ABI and are never installed by the SDK package.

set(WIENER_PROVIDER_DIR
  "${AUDIO_SDK_PREFIX_REAL}/share/audio-sdk/source/docs/task-evidence/classical-wiener-denoising/provider")
if(NOT EXISTS "${WIENER_PROVIDER_DIR}/wiener_provider.c")
  message(FATAL_ERROR "Pinned SDK package lacks the classical Wiener evidence source")
endif()

# --- noisy control: first-party bit-exact passthrough -------------------------------------
set(CONTROL_DIR "${CMAKE_CURRENT_LIST_DIR}/control")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS
  "${CONTROL_DIR}/control_provider.c" "${CONTROL_DIR}/config.json")
file(SHA256 "${CONTROL_DIR}/control_provider.c" CONTROL_SOURCE_DIGEST)
file(SHA256 "${CONTROL_DIR}/config.json" CONTROL_CONFIG_DIGEST)
configure_file("${CONTROL_DIR}/control_descriptor.h.in"
  "${CMAKE_CURRENT_BINARY_DIR}/control_descriptor.h" @ONLY)
add_library(audio_bench_control_provider MODULE "${CONTROL_DIR}/control_provider.c")
target_include_directories(audio_bench_control_provider PRIVATE "${CMAKE_CURRENT_BINARY_DIR}")
target_link_libraries(audio_bench_control_provider PRIVATE AudioSDK::audio_sdk)
set_target_properties(audio_bench_control_provider PROPERTIES
  PREFIX "" OUTPUT_NAME "audio_bench_control_provider")

# --- classical Wiener reference: pinned SDK evidence source, bench exports -----------------
set(WIENER_DIR "${CMAKE_CURRENT_LIST_DIR}/wiener")
file(SHA256 "${WIENER_PROVIDER_DIR}/wiener_provider.c" WIENER_SOURCE_DIGEST)
file(SHA256 "${WIENER_PROVIDER_DIR}/config/config.json" WIENER_CONFIG_DIGEST)
configure_file("${WIENER_PROVIDER_DIR}/config/descriptor.h.in"
  "${CMAKE_CURRENT_BINARY_DIR}/wiener_descriptor.h" @ONLY)
add_library(audio_bench_wiener_provider MODULE "${WIENER_DIR}/wiener_wrapper.c")
target_include_directories(audio_bench_wiener_provider PRIVATE
  "${CMAKE_CURRENT_BINARY_DIR}" "${WIENER_PROVIDER_DIR}")
target_link_libraries(audio_bench_wiener_provider PRIVATE AudioSDK::audio_sdk)
if(UNIX AND NOT APPLE)
  target_link_libraries(audio_bench_wiener_provider PRIVATE m)
endif()
set_target_properties(audio_bench_wiener_provider PROPERTIES
  PREFIX "" OUTPUT_NAME "audio_bench_wiener_provider")
