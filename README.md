# Auto PMV Maker for Cove

Creates song-led PMVs from Cove videos with an FFmpeg companion on Linux or a DaVinci Resolve Studio companion on Windows. Native Windows Cove starts the bundled companion in the same desktop session. Cove in Docker connects to an external companion. The companion reads source videos in place.

## Windows setup

See [Running on Linux](#running-on-linux) for the FFmpeg companion and for Cove on a NAS.

After local scripting is enabled once in Resolve Studio, PMV jobs start Resolve automatically when it is closed and wait up to two minutes for the scripting connection.

1. Install Resolve Studio, FFmpeg/FFprobe, and Python 3.11+ on the Windows PC. Open Resolve and enable local external scripting in **Preferences Ã¢â€ â€™ System Ã¢â€ â€™ General**. The companion installs missing Python packages (`yt-dlp`, OpenCV, and PySceneDetect) on first launch. If automatic installation fails, run `py -3 -m pip install -r companion/requirements.txt` from the extracted companion ZIP.
2. Install `AutoPmvMaker.zip` from the [releases page](https://github.com/jiwenjimiran/cove-auto-pmv-maker/releases) using **Cove Settings Ã¢â€ â€™ Extensions Ã¢â€ â€™ Install from URL** or **Install from ZIP**. For a source checkout, run `npm install` in `frontend`, then `powershell -File scripts/package.ps1` from the repository root to build both ZIPs.
3. Open the extension's own settings entry, **Auto PMV Maker** in the Extensions group of Cove's settings (`/settings/auto-pmv-maker`). In **Auto PMV Maker - Setup required**, click **Check renderer**, then **Run renderer compatibility check**. The job settings appear when both pass. You can choose **Skip setup checks** on first setup to open settings immediately; the choice is saved. PMV jobs still check Resolve and all media paths before rendering. Cove extracts the bundled companion, starts it hidden, and manages its private connection token. The optional compatibility check renders 25 short fixtures and saves the result for this Resolve version.
   Choose the output folder from Cove's video library tree. Music and optional project folders use an inline filesystem tree inside Cove; Project folder is under Advanced settings. You can also choose and upload a backing song directly in Create PMV without configuring a music folder. Information popovers close when clicked outside.
4. For Windows Docker, choose **External**, click **Download Windows companion**, extract it on the Resolve PC, and run `Start Companion Docker.cmd`. Enter the displayed URL and token in Cove and add container-to-Windows path mappings for each media root and the output folder. The output folder must be readable by Cove for scan import. Limit TCP 8765 in Windows Firewall to Docker's network.
   Save the companion connection and mappings before browsing music or project folders. Choose output from Cove's video library tree.

The automatic mode uses the companion bundled with the installed extension, so updating the extension updates that companion. In external mode, update the companion ZIP after upgrading the extension. The companion ZIP is also published separately for PCs that cannot access Cove's settings page.

The current Cove UI needs [the included host patch](patches/cove-ui.patch) for performer/studio/tag/segment bulk actions and detail Videos-tab actions. A sibling Cove checkout can run `git apply ../cove-auto-pmv-maker/patches/cove-ui.patch` from its root, then rebuild the Cove UI. Installing the extension ZIP alone does not change Cove's own Segments selection bar.

The Resolve compatibility check is available from Cove settings after setup and after each Resolve version change. It checks the output format, duration, audio stream, and three-pane colors. Manual inspection of transition quality and beat timing is still needed before relying on the first Studio installation. The companion health endpoint checks scripting access and FFmpeg. Cove checks the output folder setting before accepting an order. Companion health, media access, and export checks run inside the queued job before rendering, even when setup checks were skipped.

The Resolve render and compatibility checks have been exercised with Studio 21.1.1.10; other versions require their own check.

## Current implementation notes

### 0.3.2 — gentler glow, flares, and swirly bokeh

Cinematic glow, anamorphic flares (the blue horizontal streaks), and swirly background bokeh now blend at **20% of their previous contribution**: about an 80% reduction. Blending back the original image preserves detail even when highlights would otherwise saturate, and reduces the entire bokeh treatment rather than only shrinking its swirl radius. The change applies at every strength setting, including existing saved settings and cart versions, without new configuration. Subject protection, effect timing, other effects, transitions, and the overlapping pipeline retain their existing behavior. Previously rendered files are not modified.

### 0.3.1 — overlapping preparation, rendering, and scans

Orders now use a bounded pipeline. One version can animate its shots and build transitions while Resolve renders another. Completed outputs import into Cove and queue their full asset scan immediately, without waiting for the rest of the cart. In steady state this can mean **prepare version 3 / render version 2 / scan version 1**.

- Across all orders connected to one companion, there is one preparation worker, one Resolve render slot, and at most two active/prepared edits. A fast preparation stage waits with one ready edit rather than filling the disk with an entire cart. Each cart keeps up to two versions submitted; additional versions feed in as earlier ones finish.
- PMV orchestration no longer holds Cove's exclusive job queue. Covers/screenshots, previews, sprite sheets, pHash, and MD5 use the normal Cove scan service and can run alongside the PMV stages. Scans still wait for unrelated jobs already occupying Cove's scan queue.
- Submission preflight only checks files and folders. Resolve health/codec calls happen inside the protected render stage; status polling uses the cached status when Resolve is busy. Compatibility validation shares the stage locks.
- Cove progress shows both active versions and their current stages, with an aggregate percentage that does not move backward. Failures are recorded per version; cancelling an order cancels its active siblings and leaves other orders alone.
- Queued cancellations do not wait for Resolve. Shared uploaded songs and performer reference files remain available to every accepted job until its work has stopped, even when cleanup was requested by an earlier version.

No additional settings are required. Existing order numbers, version filenames, source-cast metadata, audio choices, and saved project media are preserved. Different versions may finish out of numerical order; their version indices remain stable.

### 0.3.0 — visible effects and two-shot transitions

**Effect strength** is a single Subtle / Bold / Max control (Bold by default). Each effect still has its own checkbox. The director layers a motion accent with a shot treatment, varies the vocabulary, and leaves breathing room according to the editing style. It no longer restricts the whole edit to tiny, isolated beat pulses.

- Eased, motion-blurred **slide**, **zoom**, **shake**, and **directional blur** transitions span both sides of the cut. They composite the whole visible scene, including grid and portrait panes, on a dedicated top track. Existing cell expansions keep their own animation. Song length and cut positions stay fixed.
- **Cinematic glow** persists between beats. **Anamorphic flares**, **light rays** anchored to highlights, **outline echoes**, stronger shake/recoil, RGB separation, and motion trails provide distinct looks.
- **Swirly bokeh** uses a bundled person-segmentation model to protect foreground people while applying radial background blur. This does not require Cove face records. Shots where the model cannot identify a person remain unblurred; the mask is an estimate, not Resolve Magic Mask.
- **Speed ramps** use smooth velocity curves; **super slow motion** adds short slow pockets with optical-flow interpolation and compensating acceleration. Selected source ranges, overall duration, and source audio remain aligned. This uses our OpenCV flow implementation, not Resolve's proprietary Speed Warp. Difficult occlusions can still produce interpolation artifacts.
- **Smooth morph cuts** use optical flow only between sufficiently similar compositions. Dissimilar shots fall back to an enabled blur transition, or a clean cut when blur is disabled.
- **Video-call framing** and **sky replacement** are implemented but off by default. Sky replacement keys a large blue-sky region connected to the top of a stable shot, protects detected people, and supplies a generated sunset/cloud background. It does not replace arbitrary skies or require a separately downloaded image.
- Effects and transitions are baked into selected media and imported into Resolve. Saving a project retains those media beside the `.drp`, including transition overlays. Master videos are untouched. Additional pixel processing and optical flow increase preparation time; progress reports name the current shot and transition.
- The adjacent settings receipt now includes transition plans and effect-plan counts. Conditional effects can be skipped when the content does not support them. Turning off a section prevents its scheduling. No automatic text effect is added.

Technique references: [Art 3 Studio's effects tutorial](https://www.youtube.com/watch?v=FWpnJiR4f2U), [Jamie Fenn's effects tutorial](https://www.youtube.com/watch?v=E_P-8nRbtOk), and [Blackmagic's description of optical-flow smooth cuts](https://www.blackmagicdesign.com/products/davinciresolve/edit/). The first tutorial informed slide easing/shutter blur, sustained glow, fast zooms, beat-centered shake/blur, and foreground-preserving bokeh. The second informed highlight streaks/rays, additive grayscale outlines, optical-flow retiming/morphs, call framing, and blue-sky keying. These are original automated implementations, not copies of the creators' preset packs.

Person segmentation: [OpenCV Zoo PP-HumanSeg](https://github.com/opencv/opencv_zoo/tree/main/models/human_segmentation_pphumanseg), copyright PaddlePaddle Authors, Apache-2.0 (license included). Bundled ONNX SHA-256: `552d8a984054e59b5d773d24b9b12022b22046ceb2bbc4c9aaeaceb36a9ddf24`. No model download is needed at render time.

### 0.2.3 — complete imports, source cast, visible audio mode

- **Scan to Cove** now imports the output and queues Cove's normal scan for that file with covers/thumbnails, video previews, sprite sheets (including hover assets), pHash, and MD5 enabled. This follow-up runs in Cove Jobs (from 0.3.1 onward it can overlap the remaining renders); render completion does not mean assets have finished generating.
- Performer tags copy the cast of source videos actually used in the finished PMV, with no face-data requirement. Selected but unused videos contribute no performers. A used compilation can contribute its full cast. Existing PMVs are not retroactively changed.
- **Audio mode** is visible in the main creative controls: **None** (song only), **Some** (automatic beat accents), or **All** (audio throughout each clip). Saved settings and comparison-cart variants retain their audio choices.

### 0.2.2 — fix remote-browser submission over HTTP

Order ID generation now works when opening Cove through a LAN HTTP address. The previous `crypto.randomUUID()` call required a secure browser context and ran outside the error handler, leaving the button stuck on **Queueing order…** without sending a request. IDs now use cryptographically secure `getRandomValues`, and generation failures restore the controls and show an error. Existing submission IDs remain unchanged on retry. After upgrading, reload Cove on the device where you create orders.

### 0.2.1 — responsive order queueing

**Process orders** queues promptly; segment lookups, media checks, companion startup, and Resolve preparation run in the cancellable Cove job. Progress shows selection lookup, segment batches, source-file counts, and the current version. Versions sharing the same source scope and segment filters reuse resolved sources, then independently apply layout and timestamp settings. Changed filters get a separate lookup. Resolve/media/codec checks run in the companion job instead of being duplicated before acceptance. Preparation failures appear in Cove Jobs; remaining versions still run after a per-version failure.

### 0.2.0 — automatic creative editing and comparison orders

Select scenes, open Create PMV, choose a song, and choose a layout/style. The editor automatically schedules clip effects around musical energy and onsets. Expand **Automatic effects** to individually disable musical pacing, beat punches, camera movement, impact recoil, speed ramps, motion echoes, highlight bloom, RGB accents, freeze accents, shot variety, action synchronization, movement matching, or color polish. Timing and intensity are automatic; detailed timing/output controls stay under Advanced.

Use **Add order to cart** to snapshot a version, change settings or the backing song, and add another. Edit/remove versions before **Process orders**. A cart supports up to 20 versions against the selected source scope. Each submission receives one persistent order number, and each version gets its own index: `PMVMAKER_ORDER42_name_1.mp4`, `PMVMAKER_ORDER42_name_2.mp4`. Imported outputs also receive a `PMVMAKER_ORDER42` tag. A `.settings.json` receipt beside each MP4 records settings, source ranges, music estimates, and planned effects. Choose the 25-second preview to compare quickly before a full-song order.

Orders snapshot settings at submission, resolve sources during preparation, use a shared random seed for comparison, and run through the bounded pipeline as one cancellable Cove job. Failed versions do not prevent remaining versions from rendering; the final job reports failures. Cancelling stops the current render and remaining versions. Uploaded songs are retained until the entire order exits. Retrying an accepted submission returns the original job while its receipt is available. Draft carts are local to the open dialog and are discarded by Cancel; use Cove Jobs to follow submitted work.

Effects operate on selected shot ranges before Resolve compositing, so they stay within pane masks. OpenCV performs motion analysis and image transforms; FFmpeg encodes high-quality H.264 intermediates and maps source audio through the same bounded retime. Resolve remains the final renderer, including hardware AV1 output. Generated media is temporary unless Save project is enabled. This processing adds render time and temporary disk use; source masters are never changed. Slow sections use frame blending, not neural Speed Warp. Music sections and action peaks are estimates, with restrained scheduling and cooldowns; optical-flow analysis is a motion cue, not semantic action recognition.

The compatibility check now includes three creative-effect fixtures (25 fixtures total). Re-run it after upgrading. The creative fixtures can also be run independently with `python companion/creative_smoke.py <fixture-output-folder>`.

- Resolve scripting and media import run in a separate worker process so long native calls do not block the companion's HTTP status endpoint. Sources enter Resolve in groups of 12, and Cove receives a heartbeat while a worker call is taking time.
- After each import, the worker refreshes Resolve's Media Pool and retries a small number of files that are still missing. A persistent import failure reports the missing paths and a sample returned path instead of dumping every Resolve clip property.

- Job submission compresses large source lists and retries transport interruptions with one request ID, so a lost reply cannot queue duplicate renders. Triple portrait matching first uses Cove's linked AI Faces detections and timestamped face boxes when they cover a candidate shot. If that evidence is sparse, it samples the video and compares faces with Cove face covers or performer portraits through SFace. AI Faces embeddings come from another model, so their scores are never compared with SFace scores; the similarity threshold applies to image matching only.
- Source selection supports videos, performers, studios, timed tags, and selected raw records mapped to their full displayed spans. Cove's resolved segment profile determines visible ranges, merged boundaries, and minimum duration; raw records are never used directly as PMV clip ranges. Include mode requires one or more timed segment tags. Exclude mode uses all visible full segments except selected tags. Either mode remains limited to the selected source and its filters. Videos with PMVMAKER in the title are excluded.
- The popup supports Cove audio search with selectable, playable results; a scrollable music-folder tree with track previews; direct audio-file upload; YouTube URL; and selected Cove video audio. A backing track must be selected before Create is enabled. Uploaded songs (up to 200 MB) are sent to the Windows companion, removed after the PMV job, or removed when the popup is cancelled. Per-job controls override saved defaults.
- PMV orchestration runs concurrently with Cove asset jobs; the companion serializes preparation and Resolve rendering independently. Cancellation propagates to FFmpeg and Resolve. Cove job progress names the video being analyzed, face detection when enabled, the clip being assembled, and brightness sampling when selected. The companion returns used video and segment IDs for metadata import.
- The companion sends ordered diagnostics to Cove's **Settings â†’ System Info â†’ Logs** under the `[PMV]` prefix. Logs include stage changes, scene windows, source rejections with elapsed time and rejection reasons, selected source and song ranges, pane numbers, performer names, and mean SFace similarity for accepted face matches. The displayed match confidence is a cosine similarity score, not a probability of identity. Cove also logs import completion and errors; the companion keeps a bounded event buffer until Cove polls it.
- AV1 MP4 is the default render codec; H.264 and H.265 remain selectable. AV1 requires a hardware encoder: Resolve AV1 or NVIDIA AV1 from a temporary DNxHR HQX render. No CPU encoder fallback is used. Layout checkboxes allow grid, triple portrait, and full screen; no selection means full screen. Full screen and grid use whole shots from eligible timed segments. Only triple portrait offers a Face slice, with optional matching against performers linked to the source video. Face matching uses bundled YuNet and SFace models and a configurable similarity threshold of at least 55%. The face crop preserves the full source height.
- Source selection uses only Cove full display segments after include or exclude filtering. Progressive sampling visits successive sections of those eligible segments. Timestamp limits and optional scene cycling are available in settings and per job. Performer gender presets use Cove metadata only; they do not infer gender from appearance.
- The advanced **Re-encode incompatible containers** option defaults on. For WMV/ASF sources, FFmpeg converts only selected ranges to H.264 MP4 clips before Resolve imports them. Source masters stay in place. Temporary clips are removed after the job; when Save project is enabled, the clips are kept beside the `.drp` so the project can reopen. Turning the option off excludes WMV/ASF sources in the Create preview.
- If Resolve rejects another source import, the worker probes only the rejected file. When a file named `.mp4` or `.mov` actually contains Matroska video in an MP4-compatible codec, FFmpeg stream-copies the selected ranges to real MP4 containers and retries their import. The source video codec is preserved, and only the selected ranges consume temporary space.
- Color matching defaults to None. Match brightness samples the first two seconds of each used video; Warm and Cool apply subtle channel shifts without that sampling step.
- Resolve's scripting API must be tested with a short render on the target Studio installation before relying on crop, scaling, grading, and compositing behavior. Use **Run Resolve compatibility check** in Cove settings to render all three styles, both original layouts, all source-audio modes, the grid, and both expansion transitions. It checks H.264/AAC output and samples cell colors.
- The Resolve adapter uses the current timeline-property API where available, retries a newly appended clip while Resolve initializes it, and sets project-level fill scaling so clips can inherit it if a per-clip scaling override is rejected. Any remaining property rejection identifies the video, track, timeline position, requested value, and Resolve's current value.

## Checks

Run `python -m unittest discover tests`, `python -m py_compile companion/*.py`, `dotnet run --project tests/PathChecks/PathChecks.csproj`, `dotnet run --project tests/EndpointChecks/EndpointChecks.csproj`, `dotnet run --project tests/LocalCompanionChecks/LocalCompanionChecks.csproj`, `dotnet build src/PmvMaker/PmvMaker.csproj`, and `cd frontend; npm run build`.

Resolve starts only when you create a PMV or explicitly run the compatibility check. Opening settings, checking connection status, and polling validation status never launch Resolve.

## Running on Linux

The Linux companion defaults to FFmpeg. Install an FFmpeg build with ffprobe, libx264, libx265, and libsvtav1. Windows still defaults to Resolve Studio. Set `PMV_RENDERER=ffmpeg` or `PMV_RENDERER=resolve` to choose explicitly.

### Native desktop

Install `uv` on the computer that will render, then start the companion from the extension checkout. The launcher uses `uv` to select Python 3.11 or newer and install the dependencies from `companion/requirements.txt`. [uv installation guide](https://docs.astral.sh/uv/getting-started/installation/)

```sh
./companion/start-companion.sh
```

The launcher listens on `127.0.0.1:8765` and stores a persistent token in `${XDG_CONFIG_HOME:-$HOME/.config}/cove-pmv-maker/token`. You can supply an existing token with `COVE_PMV_TOKEN` and set a different bind address with `COVE_PMV_HOST` or `--host`. Enter the token in Cove’s **External** companion settings, then run **Check renderer** and **Run renderer compatibility check**. FFmpeg saves its validation marker in `PMV_STATE_DIR`, or under `${XDG_STATE_HOME:-$HOME/.local/state}/cove-pmv-maker` by default.

For a systemd user service, place the checkout at `~/.local/share/cove-auto-pmv-maker` or edit the two installation paths in `companion/cove-pmv-maker.service`. The unit looks for `uv` in `~/.local/bin` and the system bin directories. Copy the unit into `~/.config/systemd/user/`, put any bind/encoder overrides in `~/.config/cove-pmv-maker/environment`, then run the following commands.

```sh
systemctl --user daemon-reload
systemctl --user enable --now cove-pmv-maker
```

### Cove on Synology, companion on a desktop

1. Mount the NAS media share on the desktop, for example at `/mnt/synology/media`. Give the companion access to source files and write permission for the chosen output directory.
2. Start the companion with `COVE_PMV_HOST` set to the desktop’s LAN IP. In Cove select **External**, enter `http://DESKTOP_IP:8765`, and enter the token. Allow inbound TCP 8765 on the desktop only from the NAS address as seen by the desktop. Keep the port off public interfaces.
3. Save a path mapping from the path **inside the Cove container** to the path visible to the companion. For a Cove library at `/media/videos` and the example desktop mount, use:

   ```json
   [{"containerPrefix":"/media","hostPrefix":"/mnt/synology/media"}]
   ```

   Use Cove paths in its folder settings, such as `/media/videos/PMVs` for output. The companion writes the corresponding file under `/mnt/synology/media/videos/PMVs`, and Cove scans the original container path. Add another mapping if the music folder uses a different mount. POSIX path matching is case-sensitive.

If the desktop runs Windows, set `$env:PMV_RENDERER = "ffmpeg"` in PowerShell before starting `Start-Companion.ps1 -Docker`. Use a Windows share path such as `Z:\Media` as the mapping’s companion prefix, and escape the backslash in JSON.

On an RTX 2070 Super, use `PMV_HW_ENCODER=nvenc` and choose H.264 or H.265 for GPU encoding. This card has no AV1 encoder, so AV1 falls back to CPU via `libsvtav1`. The current ONNX face detection, face matching, and person segmentation run through OpenCV on the desktop CPU. NVENC accelerates the final encode. You can inspect the chosen encoder for each codec with **Check renderer**.

### Docker companion

Build with the `companion/` directory as context. The image installs the companion dependencies with `uv` at build time. Create a private `pmv.env` file with `COVE_PMV_TOKEN` set to a random value of at least 24 characters. Create the host state directory before starting the container and give UID 1000 write access to it and the export directory.

```sh
docker build -t cove-pmv-companion companion
docker run --rm --name cove-pmv-companion \
  --env-file pmv.env -p 127.0.0.1:8765:8765 \
  -v /mnt/synology/media:/media \
  -v /var/lib/cove-pmv-maker:/state \
  cove-pmv-companion
```

For Cove and the companion on the same Docker network, join both containers to that network and set the Cove URL to `http://cove-pmv-companion:8765`. For Cove on the NAS and the companion container on the desktop, publish `DESKTOP_IP:8765:8765` and restrict the desktop firewall as above. Map the Cove and companion container paths to the same underlying share. The sample volume makes `/media` the companion’s prefix.

For NVIDIA, install NVIDIA Container Toolkit on the desktop and add `--gpus all -e NVIDIA_DRIVER_CAPABILITIES=video,compute,utility -e PMV_HW_ENCODER=nvenc`. For VAAPI, add `--device /dev/dri:/dev/dri`, allow the container user to access the host render group, and set `PMV_HW_ENCODER=vaapi`. `PMV_VAAPI_DEVICE` defaults to `/dev/dri/renderD128`. The companion tests each enabled hardware encoder and falls back to software where the device or codec cannot encode. Use `PMV_HW_ENCODER=auto` to try NVENC, then VAAPI. Software AV1 defaults to `PMV_AV1_PRESET=6` and `PMV_AV1_CRF=30`.

FFmpeg uses lossless intermediates on temporary storage. Set `TMPDIR` to a writable local drive with room for them. Set `PMV_KEEP_TEMP=1` to keep failed render intermediates and find their directory in the Cove order log.

### Shotcut project from a generated video

Select **Save Shotcut project (.mlt)** in the job options to save it beside the MP4. You can also export one after rendering.

```sh
uv run --no-project --python '>=3.11' python companion/shotcut.py '/path/to/generated.mp4'
```

Keep the MP4 and the MLT file together. Shotcut opens the rendered video as individually trimmable timeline clips and places the finished mix on an audio track. The exporter uses cut times from the adjacent `.settings.json` receipt when available. With only an MP4, it estimates cuts using scene detection. Use `--scene-threshold` to tune detection, or add `--edl generated.edl` for a CMX3600 video cut list. The effects and pane compositions remain baked into the video, so editing individual source layers requires the original source footage and edit plan.
