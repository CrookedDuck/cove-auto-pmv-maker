# Linux renderer porting notes

Step 0 audit of commit `5836dcf9158794181f90cd35dd3b728998cfbee6`. The upstream repository named in the brief and the shared `CrookedDuck` fork point to this commit.

## Companion HTTP API

All supported methods require `Authorization: Bearer <token>`, checked with `hmac.compare_digest`. The CLI accepts `--token` or `COVE_PMV_TOKEN` and requires at least 24 characters. The default listener is `127.0.0.1:8765`. Both values are already configurable with `--host` and `--port`. Responses are JSON. Failed auth returns 401, and unknown routes return 404.

| Method and route | Request | Success response |
| --- | --- | --- |
| GET `/ready` | None | 200 `{ok:true}` |
| GET `/health` | Optional `launch=1` | 200 `{ok,validated,product,version,ytDlp}` on success or `{ok:false,error}` on failure, with product/version where available. May add `busy` and return cached state during rendering. |
| GET `/validation` | None | 200 `{state,progress,message,error}`. A matching validation marker can turn an idle snapshot into complete. |
| POST `/validation` | No body required | 202 with queued validation state. Returns 200 with existing state if queued or running. |
| POST `/preflight` | Job-shaped JSON | 200 `{ok:true}` after checking source and audio paths and output/project directories. |
| POST `/jobs` | Job-shaped JSON and optional 32-character lowercase hex `X-PMV-Request-Id` for retries | 202 job snapshot. A repeated request ID returns the existing job. |
| GET `/jobs/{id}` | Optional integer `after` event cursor | 200 job snapshot with up to 250 events after the cursor, or 404 for an unknown job. |
| DELETE `/jobs/{id}` | None | 202 `{message:"Cancellation requested"}`, or 404 for an unknown job. |
| POST `/uploads` | Raw audio with `Content-Length` and `X-PMV-Extension`, up to 200 MiB and at least two seconds | 201 `{uploadId}` |
| DELETE `/uploads/{id}` | None | 200 `{deleted:true}`. Accepted jobs defer actual deletion until they release the resource. |
| POST `/references` | Raw image up to 10,000,000 bytes with `Content-Length` and positive `X-PMV-Performer-Id` | 201 `{referenceId}` |
| DELETE `/references/{id}` | 32-character lowercase hex ID | 200 `{deleted:true}` with the same deferred cleanup as uploads. |
| POST `/pick-folder` | JSON with optional `initialPath` and `title`, up to 4,096 bytes | 200 `{path}` or `{cancelled:true}` |

Jobs and preflight accept identity or gzip bodies with 4,000,000 encoded and 32,000,000 expanded byte limits. The job includes `sources` with paths, dimensions, fps, and timed ranges, `audio` with a local path, uploaded ID, video path, or YouTube URL, and `outputFolder`. Cove also sends `options`, `references`, `projectFolder`, order/variant/launch metadata, `retainUpload`, and `skipSetupChecks`. Job snapshots carry `id`, `state`, `stage` when assigned, 0–100 `progress`, `message`, `error`, `outputPath`, used video/segment IDs, matched performer IDs on completion, and sequenced `{sequence,level,message}` events. Bad job and cursor requests return 400 with `error`. Bad upload, reference, and picker requests return 400 with `message`. Codec checking currently runs internally during the job. `/health` is the existing endpoint to extend with encoder capabilities.

## Order flow and backend handoff

- `server.py:do_job` owns orchestration. It retains uploads/references and uses a two-job pipeline with one preparation slot and one render slot. `engine.py` supplies media probing, format selection, song preparation, beat analysis, audio mixing, naming, and output reservation. It makes no calls to the Resolve adapter or worker.
- Preparation preflights paths, chooses output size and fps, decodes/downloads the song, applies trim and preview settings, analyzes beats, and calls the advanced planner for full screen or the layout planner for pane and hybrid modes. Creative direction runs on the planned shots. The server records source and performer IDs, reserves the existing MP4 name, pre-renders creative effects, produces the song/clip-audio mix, prepares Resolve-incompatible media, and adds pre-rendered transition overlays.
- Under the render lock, the server checks health, the validation marker, and codec support, then launches `render_worker.py` with a JSON spec. The worker reconstructs `Clip` objects and calls `resolve_adapter.render`. It emits JSON lines with numeric `progress` and `message`. The server forwards those through job snapshots and the event log. Cove converts percentages to fractions before reporting them to `OrderProgress.cs`. Cancellation uses a marker file, with a ten-second worker kill fallback.
- The worker spec contains `clips`, `audioPath`, `outputPath`, `width`, `height`, `fps`, `options`, `projectFolder`, `mediaDir`, `cancelPath`, and `requireValidation`. Each clip carries `video_id`, `path`, `source_start`, `duration`, `record_start`, `pane`, `segment_id`, `accent`, `crop_center`, `face_track` (time and horizontal center), `matched_performer_id`, `mirrored`, `layout_role`, `expansion_from`, `expansion_duration`, `underlay`, `expansion_layout`, and `transition_overlay`. Times are in seconds. Retime knots and transition records live in separate preparation plans and the receipt. The worker sees replacement media and overlay clips with those effects baked in.
- On success the server writes the schema-2 `.settings.json` receipt with options, tempo, sections, original clips, effects, transitions, counts, output path, and Resolve version. Order names use `PMVMAKER_ORDER<n>_<name>_<i>.mp4`, with `(n)` for collisions. Cleanup releases media references and the reservation marker, and removes partial MP4/project media on failure. The temporary directory is currently always cleaned. Resolve project export keeps generated media and the audio mix beside the project.

## Resolve operations and effect ownership

- The adapter locates and optionally starts Resolve Studio, checks the scripting API and version (20.3.1+) and matches the product/version against validation schema 6. It creates a temporary project, sets dimensions, fps, fill scaling and a zero-start timecode, then imports unique paths in batches of 12. It collects delayed media-pool entries, retries missing paths, and remuxes mislabeled containers when allowed. It reads source fps and frame counts and converts source and timeline positions separately.
- Resolve appends video-only source ranges to pane tracks, assigns separate tracks for hybrid full-screen clips and transition overlays, and reserves additional tracks for dissolve, flash, and glitch passes. Clip properties implement scaling, zoom, pan, tilt, crop, mirror, opacity, and compositing. Face-track intervals split the placed clips to change crop center. Fusion animates expansion over the continuing pane underlay using Transform and, for portrait, a transparent Background, RectangleMask, and Merge. CDL slopes apply warm/cool or luma-matched color. The direct/legacy path uses opacity overlays for dissolves, additive flashes, difference-mode glitches, and accent/cinematic zooms. The regular job marks creative and transition work as managed. The adapter has no native speed-change or transition API call.
- Resolve appends the prebuilt mix on a single audio track, saves the project, selects a single-clip all-frames render with target path, dimensions, fps, and AAC at 48 kHz where applicable, and starts/polls/stops/deletes the render job. It uses native MP4 H.264, H.265, or hardware AV1, with DNxHR HQX and FFmpeg NVIDIA AV1 as the fallback when native AV1 is rejected. It verifies the produced codec, optionally exports `.drp`, then closes and deletes the temporary project.
- `creative_edit.py` and `creative_pixels.py` already implement the camera, glow, flare, echo, PP-HumanSeg bokeh, and other pixel effects, including speed ramps, freeze accents, and optical-flow slow motion. They encode selected ranges through FFmpeg and update face-track times and optional source audio with the same retime knots. `advanced_edit.py` and `layout_edit.py` plan source placement and face centers. `transition_edit.py` already composes scenes and pre-renders slide, zoom, shake, blur, and optical-flow morphs. Its centered frame windows replace the corresponding timeline frames and preserve duration. Morphs skip incompatible shots or fall back to blur when enabled. `engine.probe` already wraps ffprobe. `media_compat.py` uses that probe for Resolve-specific WMV/ASF conversion and container repair.

### FFmpeg transition mapping

| Family | Implementation | Visual difference |
| --- | --- | --- |
| `cut` | Concatenation | No intentional difference. |
| `dissolve` | `xfade=transition=fade` | Continuous centered blend in place of Resolve's legacy stepped opacity. |
| `slideTransitions` | `slideup` / `slidedown` | Standard xfade omits the eased motion-blur shutter. |
| `zoomTransitions`, `shakeTransitions`, `blurTransitions` | Existing OpenCV pre-render | Same effect code, then encoded as part of the FFmpeg timeline. |
| `smoothMorph` | Existing optical-flow pre-render | Retains the shot-compatibility check and configured blur fallback. |

Native transition windows replace a fixed span of timeline frames. They hold the nearest selected edge frame when the window needs more footage. Chunks break between complete windows, keeping later beat positions fixed.

## Windows and Linux seams

- The three CMD entry points invoke `Start-Companion.ps1` through PowerShell. It selects `py -3` or `python`, checks FFmpeg/ffprobe on PATH, reads or creates a persistent token next to the scripts, and supports a Windows validation flow and Docker mode listening on all interfaces. Folder selection invokes STA PowerShell with a WinForms dialog and `CREATE_NO_WINDOW`. The worker guards that flag with `os.name`. The companion watches its managed Windows parent through `ctypes.windll.kernel32`. Other Python child-process calls use argument arrays.
- Resolve discovery uses `RESOLVE_SCRIPT_API` with a Windows ProgramData default, and `RESOLVE_EXECUTABLE`, `tasklist.exe`, and Program Files defaults for launching. It adds the scripting modules directory to `sys.path` on import. The validation marker also assumes a writable companion installation. Uploads and references use `gettempdir()` and seven-day expiry. Render and fixture temporary directories already use portable APIs.
- `LocalCompanion.cs` owns bundled lifecycle in interactive native Windows only. It extracts the ZIP, finds `py.exe`/Python, starts hidden processes, owns the token/port, and stops its child process tree. Linux can use the existing external URL/token configuration. `SourceResolver.cs` uses local filesystem checks and native `Path.Combine`, with Windows-compatible output name sanitization. Actual prefix mapping lives in `PmvMakerExtension.ToHost/ToCove`. It already picks POSIX separators for POSIX destinations, but matches paths case-insensitively and treats backslashes as separators even for POSIX prefixes. Preserve longest-prefix and component-boundary behavior and Windows drive/UNC handling, with case-sensitive POSIX paths and a round-trip test. Remote companions require explicit mappings.
- The common Python stack currently lists yt-dlp, OpenCV headless, and PySceneDetect, with NumPy pulled in by OpenCV and imported directly by the app. Beat analysis already uses FFmpeg and NumPy. Resolve's scripting API ships with Studio. The port installs PySceneDetect's headless distribution to avoid installing a second OpenCV variant.

## Existing verification

| Tests or fixtures | Coverage and Resolve dependency |
| --- | --- |
| `test_engine`, `test_advanced_edit`, `test_layout_edit`, `test_cove_face_data` | Format and scene planning, beat/bar cadence, timed ranges, pane geometry, face matching, and output naming/reservation. No live Resolve. |
| `test_creative_edit`, `test_expressive_effects`, `test_media_pipeline` | OpenCV effects and optical flow, retime bounds, transitions, synthetic FFmpeg video/audio and all three audio modes. No live Resolve. |
| `test_companion_api`, `test_order_pipeline`, `test_resolve_adapter`, `test_media_compat` | Auth, uploads, polling, cancellation, concurrent stages, project-media cleanup, remux/range conversion and adapter behavior. Resolve calls are mocked or use a stub worker, so these checks can stay active on Linux with explicit backend selection. |
| `PathChecks`, `EndpointChecks`, `LocalCompanionChecks` | Mapping, naming, source eligibility, endpoints, order progress/import, and managed process lifecycle. Local lifecycle already skips outside interactive Windows. Build requires .NET 10 and a sibling `cove` checkout with Cove.Core, Cove.Sdk, Cove.Plugins, and Cove.Data. |
| `companion/smoke.py` and `companion/creative_smoke.py` | Live Resolve compatibility check. 18 style/layout/audio variants, 1 mirror fixture, 3 grid/expansion fixtures, and 3 creative layout fixtures. Video format, pixels, audio and duration are checked. Before the port the base smoke fixtures expected H.264 but omitted `outputCodec`, and the creative CLI required a scratch-directory argument. Both are now handled explicitly. |
| `scripts/validate_advanced.py`, `validate_codecs.py`, `validate_mirror.py`, `validate_new_layouts.py` | All use live Resolve today. They check advanced cadence/mirrored pairing, three MP4 codecs and AAC, visible mirror geometry, and grid/portrait expansion. |

## Port decisions and visual differences

- Preserve all three source-audio modes in one 48 kHz AAC track. Add a short final fade and trim to the video. Software AV1 is the Linux default, with NVENC/VAAPI selected only when enabled and usable.
- FFmpeg uses an 8-bit square-pixel CFR pipeline. Crop boundaries are snapped to even pixels for 4:2:0 and tracked crops change at the midpoint between detections. Grid zoom and portrait reveal approximate Fusion expansion, with eased FFmpeg expressions and the existing pane underlay. The legacy direct-fixture flash/glitch use brightness/chroma shifts, and FFmpeg RGB grading can differ slightly from Resolve CDL color.
- Windows keeps .drp export. FFmpeg can save a Shotcut project using the exact cut boundaries in the receipt. An MP4-only export estimates those boundaries by scene detection. The MLT references the rendered MP4 and its final audio mix. The CLI can also export the video cut list as CMX3600 EDL.
- The extension and check projects build against the sibling `yourcove/cove` checkout on `main`, tested at `75a91276a2802f36318f208229dcf1f6e5ffb82d`.
