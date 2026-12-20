# Audio SDK benchmarks

Audio Bench includes the two installed audio-sdk processors and three
implemented SDK pipeline fixtures. The **SDK references** filter also shows
measurements imported from the SDK's pinned algorithm reports. A reference row
links directly to its source report and identifies it by digest. These rows
describe the specific synthetic stimuli in each report.

| SDK component | Bench results |
| --- | --- |
| SpeexDSP noise suppression | VoiceBank+DEMAND speech scores and paced synthetic load |
| 80 Hz high-pass filter | VoiceBank+DEMAND speech scores and paced synthetic load |
| Capture pipeline | Paired synthetic SI-SDR and interval conservation for the full chain, advisory variant and individual stage controls |
| Duplex pipeline | Synthetic echo-only ERLE and double-talk near-end ratio |
| Session control pipeline | Switched sessions and rejection of old-epoch or duplicate samples |

The installed processors both ran against all 824 official VoiceBank+DEMAND
pairs using the pinned SDK package. Absolute scores and SI-SDR improvement use
the same noisy/clean pairs. Each paired delta names the other SDK built-in as
its baseline. Paced-load rows describe the observed macOS arm64 runner and the
specific 1–16 stream synthetic workload.

The reference catalog covers additional implemented DSP fixture families,
including echo cancellation, feedback suppression, dereverberation, voice
activity, dynamics, restoration, packet-loss concealment and time-scale
modification. [The measured fields and their report paths](../qualification/sdk-reference-metrics.json)
define the projection. The [coverage ledger](../coverage/LEDGER.md) tracks the
wider SDK evidence inventory, including research, tools and deferred adapters.
Buffered playout, offline cleanup, receive conditioning, and offline voice
remain deferred pipelines and have no end-to-end benchmark rows. Individual
implemented reference algorithms in those areas have their own fixture rows.

The public Pages workflow reads the result-only index from the `benchmark-results` branch. Each result links to its measurement or synthetic source report and includes the pinned source revision and evidence digests.
