# Media and documents (phase P4)

SUAR can read what is said in an audio or video file, the text shown on screen in a video,
and the text of documents. Everything is read on this Mac. Each passage it hands to the model
is stored first and carries a place: a time range, a page, a slide, a row range or a frame.
The model can only cite those stored passages, and the same citation check that guards web
research guards them.

## What it does

| Tool | What it returns | Locator |
| --- | --- | --- |
| `media.inspect` | Container, duration, tracks, whether captions exist (sidecar or embedded). Nothing is decoded. | none |
| `media.transcribe` | What is said. Captions are used when the file has them (`talk.srt`, `talk.en.vtt` next to the file, or an embedded caption track); otherwise speech is recognised on this Mac. | `start_ms`, `end_ms` |
| `media.frames` | Text shown on screen (slides, code, titles). Frames are sampled every 2 s, consecutive frames that look the same are one scene, each scene is read by OCR once. | `start_ms`, `end_ms`, `frame` |
| `media.timeline` | Captions, speech and on-screen text merged in time order, from what the two tools above already stored. Takes a time window or a question. Processes nothing new. | as above |
| `document.read` | Text of a PDF (pages without a text layer are read by OCR), DOCX, XLSX, PPTX, plain text, Markdown, CSV, HTML, or an image of text. | `page`, `paragraphs`, `sheet` + `rows`, `slide`, `lines`, `image` |

All five are READ tools with private output. A scope must list the tool name as a capability
and the file must be inside one of the scope's roots.

Passages come back with an id (`E1`, `E2`, ...). Times inside a passage are written as
`[00:03-00:07]`, so an answer that says "at 00:03" can be checked against the passage.
Sources are stored with kind `TRANSCRIPT` (captions and speech), `OCR` (on-screen text and
pictures of text) or `LOCAL` (documents).

## How the owner uses it

```
suar scope grant talks --root ~/Talks --capability media.inspect --capability media.transcribe \
    --capability media.frames --capability media.timeline --capability document.read
suar run --scope talks "What does talk.mov say about retries, and what code is on the slides?"
suar media list                 # files whose text is stored, and which layers
suar media forget ~/Talks/talk.mov   # delete everything derived from one file
```

A long file is processed in several calls. Each finished sentence or scene is committed as it
arrives, so a timeout, a cancellation or a crash loses at most the item in flight; the next
call continues from where the last one stopped and the result says `status: partial` with
`covered_until` until it is complete. Progress is reported as `media.progress` events.

Settings live under `[features.media]` in the config file (defaults in brackets):
`locale` [en-US], `max_media_mb` [16384], `max_media_minutes` [360], `max_document_mb` [64],
`max_copy_mb` [2048], `memory_ceiling_mb` [2048], `frame_interval_seconds` [2],
`max_scenes` [300], `max_pages` [500], `max_image_megapixels` [40], `max_archive_mb` [256],
`max_archive_entries` [5000], `max_compression_ratio` [200], `max_text_chars` [1000000],
`merge_tolerance_ms` [1500], `retention_days` [30; 0 keeps forever].
`cloud_speech` exists only so that setting it to anything but `false` is a startup error.

## Deviation from the manual: Apple frameworks instead of Whisper and FFmpeg

The manual names Whisper and FFmpeg. This Mac has neither and nothing may be installed
system-wide, so one Swift command-line helper, `suar-media` (`apps/helpers/media/`, built with
`scripts/build_helper.sh media`), does the native work:

| Job | Manual | Used here |
| --- | --- | --- |
| Container, tracks, audio decoding, frame sampling, embedded captions | FFmpeg | AVFoundation |
| Speech to text | Whisper | Speech framework: `SpeechAnalyzer` with `SpeechTranscriber` |
| OCR | (unspecified) | Vision `VNRecognizeTextRequest`, accurate level |
| PDF text | poppler-style tool | PDFKit |

Consequences worth knowing:

- Speech recognition runs on the device only. There is no server path in the code and no
  setting that enables one. `SFSpeechRecognizer` is not used: on this Mac it reports no
  on-device support for en-US and it is the API that can send audio to Apple.
- File transcription with `SpeechAnalyzer` did not ask for the Speech Recognition permission
  (the authorization status was "not determined" before and after). No microphone is used.
- The language model must already be installed by macOS. The helper never downloads one. If
  it is missing the tool fails with `SPEECH_MODEL_MISSING` and says which locales exist.
  `suar doctor` (through the running supervisor) shows a `media.speech` row.
- Formats are those AVFoundation opens (MOV, MP4, M4A, WAV, AIFF, CAF, MP3, FLAC, ...).
  Matroska, WebM, AVI and Ogg are reported as unsupported; they are not converted.
- Speakers are not identified. The result says so.

## Forgetting

`suar media forget` (by id, or any path the file's text was read from) and `retention_days`
delete the index, stored text and citations, and blank the passages in task action records and
reports. A task that held such a passage can no longer become a training example. Not reached:
the model's own summaries, files a task wrote with the text, and older backups. A forget is not
re-applied after a restore.

## Safety properties

- Copies of one file share one index, but each citation names the path its reader used, and a
  caption file's text is shown only where that same caption file sits beside the media.

- The file is snapshotted first (APFS clone of the opened file, or a bounded copy on other
  volumes) into a private folder under SUAR's staging directory; the helper reads only that
  snapshot. The folder is removed when the action ends, also on failure and cancellation,
  and leftovers of a crashed supervisor are removed at the next start.
- The helper runs with a fixed argument list under the existing sandbox adapter: no network,
  no writes outside its folder, no read access to SUAR's state. One exception is required:
  it may write `~/Library/Caches/suar-media`, where macOS keeps Vision's compiled text model
  for the binary. Without it every OCR call recompiles the model (about a minute). The
  sandbox adapter also opens the standard package-manager caches whenever any writable root
  is given; the helper never uses them. The first OCR call after a macOS update compiles the
  model once and can take one to two minutes.
- The helper has a memory ceiling (`memory_ceiling_mb`, checked ten times a second), a time
  limit per call, a cap on output size, and stops when the Mac reports serious thermal
  pressure. Size, duration, page, scene and pixel budgets are checked before work starts
  where the header allows it.
- Office files are parsed in Python with the standard library only: entry count, declared
  size, compression ratio and expanded bytes are limited; member names that climb or are
  absolute are refused; XML that declares a DOCTYPE or entities is refused; external
  relationships are ignored; macros are never run (their presence is noted); encrypted files
  are reported as locked.
- A PDF that forbids both copying and accessibility extraction is reported as
  `DOCUMENT_RESTRICTED`; the restriction is not worked around. A password-protected one is
  `DOCUMENT_LOCKED`.
- Text from a file is data. Each stored unit starts with a locator line written by SUAR and
  the file's own lines are indented beneath it, so text cannot pose as a locator. Control and
  invisible characters are removed and secrets are redacted before anything is stored.

## What it will not do

- It does not understand pictures. Only text read from sampled frames or pages is known;
  charts, diagrams, gestures and motion are not analysed, and every result that involves
  video says so. A transcript result on a video says when on-screen text was not read.
- It does not summarise what it could not read. With no audio track and no captions, no
  recognisable speech, no installed speech model, no video track or no readable text, the
  tool fails with a reason and a `missing` list, and nothing is stored or citable.
- It does not send audio, frames or documents anywhere, download speech models, convert
  unsupported containers, run macros or scripts, open files outside the scope's roots,
  follow a symbolic link as the final path component, or bypass document protection.
- It does not read legacy Office files (`.doc`, `.xls`, `.ppt`), RTF, or EPUB.
- Spreadsheet formulas are shown as their stored values, not evaluated.

## Fetched PDFs

`suar.media.reader.pdf_reader(config, paths)` returns an `async (FetchReceipt) -> Document`
for the `reader` hook of `Research`, so `web.fetch` can return passages from PDFs with page
marks. It is not wired by this phase because the wiring is one line in a shared file:

```python
# src/suar/supervisor/service.py, in Supervisor.__init__
from suar.media.reader import pdf_reader
self.research = research or Research(
    self.database, self.artifacts, config, reader=pdf_reader(config, paths)
)
```

## Recovery

| Symptom | What to do |
| --- | --- |
| `HELPER_MISSING` | Run `sh scripts/build_helper.sh media`. |
| `SPEECH_MODEL_MISSING` / `SPEECH_LANGUAGE_UNSUPPORTED` | SUAR does not install speech models. Set `locale` to one the error lists as installed, or add the language to macOS first. Captions still work. |
| `status: partial` | Call the same tool again; it continues. `missing` says why it stopped (time, heat, frame budget). |
| First OCR call is very slow | One-time model compilation by macOS; later calls take well under a second. |
| `TOO_LARGE`, `TOO_LONG`, `ARCHIVE_LIMIT` | Raise the matching setting if the file is trusted. |
| `PERMISSION_DENIED` | macOS refused the read. Grant SUAR access to that folder (Privacy & Security > Files and Folders) or move the file. |
| `STALE_REVISION` | The file changed while it was read; run the tool again. |
| Wrong or stale text stored | `suar media forget <path>` and read the file again. Stored text is also deleted `retention_days` after its last use. |
| Supervisor killed mid-way | Nothing to do: staged copies are swept at start and the task resumes from the stored part. |
