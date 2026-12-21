# Audio Pro benchmark coverage

The public results page publishes aggregate observations from the private
submitter runner. Each row includes a private source identity hash and a
source revision. The underlying source, weights, audio, trace payloads, and
machine-local paths stay in the evaluation workspace.

## Tiny16 processor

The VoiceBank+DEMAND comparison covers all 824 test pairs using the exact
Tiny16 weights approved for evaluation. The result includes paired quality
deltas against the same-host SpeexDSP noise-suppression reference. The separate
paced synthetic load run reports raw measurements on the submitter's host.
The recorded permission covers aggregate scores.

## Synthetic fixtures

| Pipeline | Published workload |
| --- | --- |
| Tiny16 capture | Synthetic quiet input, sample accounting, and stage/drain delay with the pinned Tiny16 model and synthetic activity tap |
| Native48 capture | Identity and limiter control on full-scale synthetic PCM |
| Reference-aligned duplex | Synthetic paired render and capture with echo-only and overlap diagnostics |
| Room treatment | Late-tail, near-end and transient measurements for WPE, residual suppression and the combined recipe |
| Adaptive capture | Quiet synthetic activity windows for energy and synthetic Silero observers |
| Explicit-clock playback | Rate changes, sample conservation and queue outcomes including an adverse rate |
| Multi-stream service | Synthetic scalar and batch admission, delivery fairness and overload |

Standalone rows label SDK conformance checks and model-free trace fixtures.
These rows report the specific case or check and carry no device, listening,
or release qualification. Native48 model variants remain subject to their
exact asset and rights requirements. The Silero and DPDFNet trace fixtures
use synthetic inputs or test backends. The Tiny16 source revision identifies
the alignment-corrected evaluation build.

Reproduce the native reports in an authorized private checkout using its
opt-in CMake and CTest instructions. The catalog in
[`qualification/pro-fixture-metrics.json`](../qualification/pro-fixture-metrics.json)
names each expected report and approved numeric selector. Run
`scripts/project_pro_fixtures.py --help` to project the reviewed report
directory into a public results index. The projection records SHA-256 digests
for the report, metric configuration and projection script.
