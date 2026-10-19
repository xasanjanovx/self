# Jess Android recovery build

Maintained recovery build for the owner's JES 2.27 APK. This is **not the lost original Kotlin/Gradle project**: unchanged features are retained as original bytecode, with strict, hash-pinned patches and replacement Java classes. New Android work lives in `src/`; compile-only ABI stubs are never packaged.

## Build on Windows

Requires Python 3.11+ and the owner's original APK (not committed because it contains private configuration).

```powershell
python jarvis-android/tools/bootstrap.py
python jarvis-android/build.py --base-apk C:/path/to/JES-2.27.apk
python jarvis-android/tools/check.py
```

Bootstrap pins tool versions and checks hashes. The build verifies the base APK SHA256, all patch anchors, assembles DEX/resources, aligns native libraries and verifies the resulting APK signature. Output: `dist/JES-2.28-preview.apk`.

The old signing key was not recovered. Preview therefore uses package **`uz.flow.jes.preview`**, label **JES Preview**, its own local key, and can coexist with `uz.flow.jes` 2.27. Back up `.local/preview.p12` and the base APK to retain the ability to update this preview. Neither private file belongs in Git. The keystore password is a local development password; this is a test-signing workflow.

## Implemented

- Silero VAD freezes noise adaptation during speech; guarded energy fallback if the model fails. The existing personal wake templates and server speaker verification remain enabled.
- Wake requests belong to a specific attempt; late results cannot activate a newer attempt. Phone verification budget matches the network path instead of expiring while its HTTP request still runs.
- Valid zero-length reads restart the recorder instead of spinning; platform microphone silencing is observed and surfaced as status.
- Every wake greeting passes the continuation decision; cached greetings no longer skip it. Continuation audio is buffered. Existing half-duplex behavior is retained.
- Night scheduling and its settings row are removed; the existing 20-minute screen-off rule and its charging exception remain.
- Voice enrollment uses 16 “Эй, Джесс” samples, with ordinary, quiet, lower and higher voice prompts, followed by the existing reading/profile checks.
- Conversation panel has stable typography, separate owner/Jess blocks, complete selectable text, bounded scrolling and no glow. Touchable windows cover only the panel/capsule. It collapses while a native message draft is shown.
- Native AyuGram/Xiaomi SMS draft protocol: resolve recipient, open app, verify header/editor, fill text, acknowledge readiness, then ask “Отправить?”. Edits and cancellation are supported. The send action checks recipient/text again, records consumption before a single click and never retries an uncertain outcome.

## Install and validate on the owner's phone

1. Install the preview APK alongside 2.27. Stop background listening in the old version while testing, so both apps do not compete for the microphone or commands.
2. Grant microphone/notification access and enable the preview's foreground operation in HyperOS. Enable its accessibility service and overlay access for the panel/native drafts. Android may require explicitly allowing restricted settings for a sideloaded app.
3. Open the existing voice-enrollment screen; record the 16 phrases as prompted and complete the reading. Local templates are new because preview has separate app storage; the Telegram server session remains on the server.
4. Test name-only vs name-plus-command, quiet/lower/higher voice, screen on/off, music/background noise, screen-on recovery after the existing 20-minute pause. Measure misses and time to first audio; host checks do not establish phone recognition accuracy.
5. Verify AyuGram and the chosen default SMS app with a harmless message to a test recipient: recipient/text correct, question after visible draft, edit, cancel, manual send, repeated “да”, lock/unlock. Versions and actual accessibility layouts are not yet verified on this Xiaomi. The adapter rejects unknown/unverifiable layouts.

## Current limits

The preview is built and statically checked; no device was attached during initial development. Native UI adapters and measured speech quality need device validation. Server-side changes are required for native draft acknowledgement and Live audio behavior; deploy the matching backend before testing those features.

Regular SIM calls can still dial, but synthesized voice injection into SIM audio is not implemented: the required device/system capability is unavailable with the current ordinary app permissions. Google Cloud's official remaining credit also needs an authenticated authoritative source; local estimates are labeled and not treated as that balance.

Silero model: [snakers4/silero-vad](https://github.com/snakers4/silero-vad), pinned model commit `bfdc0193023f121ea5b3cc7b176dbed570a68a59`; MIT license in `licenses/silero-vad.txt` (also included in the APK). Kotlin and ONNX Runtime are already present in the original application; downloaded compile-time jars do not replace its runtime libraries.
