"""Reproducible recovery build from a hash-pinned owner APK; secrets stay untracked."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import zipfile

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
BASE_SHA256 = "90a9ef831b91074522b0428c144580aed86d42a712bbedf3212349fd3eb71e66"


def run(*args: object) -> None:
    subprocess.run([str(a) for a in args], check=True, cwd=REPO)


def method(text: str, name: str, transform) -> str:
    matches = [m for m in re.finditer(r"^\.method[^\n]*\n.*?^\.end method", text, re.M | re.S) if name in m.group().splitlines()[0]]
    if len(matches) != 1:
        raise ValueError(f"Expected one method {name}, found {len(matches)}")
    match = matches[0]
    return text[:match.start()] + transform(match.group()) + text[match.end():]


def once(text: str, before: str, after: str) -> str:
    if text.count(before) != 1:
        raise ValueError(f"Patch anchor missing or ambiguous: {before[:90]}")
    return text.replace(before, after, 1)


def patch(decoded: Path, tools: Path) -> None:
    service_path = decoded / "smali_classes2/uz/flow/jarvis/JarvisService.smali"
    service = service_path.read_text(encoding="utf-8")
    # Remove only the time-of-day branch; preserve other pause rules verbatim.
    def night(body):
        start = body.index("    invoke-static {}, Ljava/util/Calendar;->getInstance()")
        end = body.index("    :cond_6", start)
        return body[:start] + "    goto :cond_6\n\n" + body[end:]
    service = method(service, "pauseReason()", night)
    # A cached greeting must never skip the continuation decision.
    def greeting(body):
        start = body.index("    if-nez p4, :cond_b")
        end = body.index("    :cond_a", start)
        return body[:start] + "    if-nez p4, :cond_b\n\n    goto :cond_a\n\n" + body[end:]
    service = method(service, "startLive(Ljava/util/List;", greeting)
    # Existing continuation path waits 400ms; use 320ms, retaining owner checks.
    service = method(service, "onLiveChunk([S", lambda b: b.replace("0x190", "0x140"))
    service = method(service,"onIdleChunk([S",lambda b: once(b,"    .locals 11","    .locals 11\n\n    invoke-static/range {p1 .. p1}, Luz/flow/jarvis/SpeechFrontEnd;->accept([S)V"))
    service = method(service,"onCreate()",lambda b: once(b,"    invoke-super {p0}, Landroid/app/Service;->onCreate()V", "    invoke-super {p0}, Landroid/app/Service;->onCreate()V\n\n    invoke-static/range {p0 .. p0}, Luz/flow/jarvis/SpeechFrontEnd;->init(Landroid/content/Context;)V"))
    # Phone budget includes queue + network + server fallback (old phone:4s, HTTP:6s).
    service = method(service, "onVerifyChunk([S", lambda b: b.replace("0xfa0", "0x1f40"))
    service = method(service, "startVerify(Ljava/util/List;", lambda b: once(b, "    .locals 2", "    .locals 2\n\n    invoke-static {p0}, Luz/flow/jarvis/VoiceRecovery;->begin(Ljava/lang/Object;)J\n\n    move-result-wide v0"))
    # Keep the existing recording/quality checks; make all 16 prompts match the chosen phrase and voice variants.
    def enroll_prompt(body):
        return re.sub(r"    sput-object ([vp]\d+), Luz/flow/jarvis/JarvisService;->status:Ljava/lang/String;",
            lambda m: "    invoke-static/range {p0 .. p0}, Luz/flow/jarvis/VoiceRecovery;->enrollmentStatus(Ljava/lang/Object;)Ljava/lang/String;\n\n    move-result-object "+m[1]+"\n\n"+m[0],body)
    service=method(service,"startEnroll()",enroll_prompt)
    service=method(service,"onEnrollClip(Ljava/util/List;",enroll_prompt)
    service = method(service, "onVerifyChunk$lambda$62", lambda b: once(b,
        "    iput-object p1, p0, Luz/flow/jarvis/JarvisService;->verifyResult:Lorg/json/JSONObject;",
        "    invoke-static {p0, p1}, Luz/flow/jarvis/VoiceRecovery;->result(Ljava/lang/Object;Lorg/json/JSONObject;)V"))
    # Observe valid but platform-silenced microphone streams, not just negative read codes.
    anchor = "    invoke-virtual {v8}, Landroid/media/AudioRecord;->startRecording()V"
    service = once(service, anchor, "    invoke-static {v8}, Luz/flow/jarvis/VoiceRecovery;->observe(Landroid/media/AudioRecord;)V\n\n" + anchor)
    service=method(service,"access$getStatus$cp()",lambda b:once(b,"    return-object v0","    invoke-static {v0}, Luz/flow/jarvis/VoiceRecovery;->displayStatus(Ljava/lang/String;)Ljava/lang/String;\n\n    move-result-object v0\n\n    return-object v0"))
    # Blocking reads returning zero must not spin forever without processing listen requests.
    read_pattern=r'(invoke-virtual[^\n]*Landroid/media/AudioRecord;->read\(\[SII\)I\n\s*move-result (v\d+))'
    service,count=re.subn(read_pattern,lambda m:m[1]+"\n\n    invoke-static/range {"+m[2]+" .. "+m[2]+"}, Luz/flow/jarvis/VoiceRecovery;->checkRead(I)V",service)
    if count!=1: raise ValueError("Audio read anchor missing")
    # Capability is explicit; old 2.27 phones retain their old message transport.
    service = method(service, "deviceInfo()", lambda b: once(b, "    return-object v0", "    invoke-static {v0}, Luz/flow/jarvis/NativeDrafts;->capabilities(Lorg/json/JSONObject;)Lorg/json/JSONObject;\n\n    move-result-object v0\n\n    return-object v0"))
    service_path.write_text(service, encoding="utf-8")
    model=tools/"silero_vad.onnx"
    if hashlib.sha256(model.read_bytes()).hexdigest()!="1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3": raise ValueError("Silero model checksum mismatch")
    shutil.copy2(model,decoded/"assets/silero_vad.onnx")
    (decoded/"assets/licenses").mkdir(exist_ok=True)
    shutil.copy2(ROOT/"licenses/silero-vad.txt",decoded/"assets/licenses/silero-vad.txt")
    callback_path = decoded / "smali_classes2/uz/flow/jarvis/JarvisService$$ExternalSyntheticLambda57.smali"
    callback = callback_path.read_text(encoding="utf-8")
    callback = once(callback, "# direct methods", ".field private final epoch:J\n\n# direct methods")
    callback = method(callback, "constructor <init>", lambda b: once(once(b, ".locals 0", ".locals 2"), "    return-void",
        "    invoke-static {p1}, Luz/flow/jarvis/VoiceRecovery;->epoch(Ljava/lang/Object;)J\n\n    move-result-wide v0\n\n    iput-wide v0, p0, Luz/flow/jarvis/JarvisService$$ExternalSyntheticLambda57;->epoch:J\n\n    return-void"))
    def request(body):
        body = once(body, ".locals 6", ".locals 8")
        body = once(body, "    .line 0", "    iget-wide v6, p0, Luz/flow/jarvis/JarvisService$$ExternalSyntheticLambda57;->epoch:J\n\n    invoke-static {v6, v7}, Luz/flow/jarvis/VoiceRecovery;->enter(J)V\n\n    .line 0")
        return once(body, "    return-void", "    invoke-static {}, Luz/flow/jarvis/VoiceRecovery;->leave()V\n\n    return-void")
    callback_path.write_text(method(callback, "run()", request), encoding="utf-8")
    noise_path = decoded / "smali_classes2/uz/flow/jarvis/Endpointer.smali"
    noise = noise_path.read_text(encoding="utf-8")
    noise = method(noise, "updateNoise(D)", lambda _: """.method public final updateNoise(D)V
    .locals 2
    iget-wide v0, p0, Luz/flow/jarvis/Endpointer;->noise:D
    invoke-static {v0, v1, p1, p2}, Luz/flow/jarvis/VoiceRecovery;->noise(DD)D
    move-result-wide v0
    iput-wide v0, p0, Luz/flow/jarvis/Endpointer;->noise:D
    return-void
.end method""")
    noise_path.write_text(noise, encoding="utf-8")
    # Remove the obsolete night row while preserving the surrounding settings.
    main_path = decoded / "smali_classes2/uz/flow/jarvis/MainActivity.smali"
    main = main_path.read_text(encoding="utf-8")
    def settings(body):
        anchor=body.index("->getNightOff()Z")
        start=body.rfind("    .line 468",0,anchor)
        end=body.index("    .line 484",anchor)
        if start<0: raise ValueError("Night preference boundary missing")
        return body[:start]+body[end:]
    main = method(main, "buildSettings()", settings)
    main_path.write_text(main, encoding="utf-8")
    for source in (decoded/"smali_classes2/uz/flow/jarvis").glob("*.smali"):
        text=source.read_text(encoding="utf-8")
        if '"2.27"' in text:
            source.write_text(text.replace('"2.27"','"2.28-preview"'),encoding="utf-8")
    api_path = decoded / "smali_classes2/uz/flow/jarvis/Api.smali"
    api=api_path.read_text(encoding="utf-8")
    api=method(api,"wakeCheck([S", lambda b: once(b,"    const/16 p2, 0x1770", "    invoke-static {p1}, Luz/flow/jarvis/NativeDrafts;->capabilities(Lorg/json/JSONObject;)Lorg/json/JSONObject;\n\n    move-result-object p1\n\n    const/16 p2, 0x1770"))
    api_path.write_text(api,encoding="utf-8")
    # New action handler, before the original action switch.
    actions_path = decoded / "smali_classes2/uz/flow/jarvis/Actions.smali"
    actions = actions_path.read_text(encoding="utf-8")
    def action(body):
        pos = re.search(r"    \.locals \d+\n", body).end()
        hook = """
    iget-object v0, p0, Luz/flow/jarvis/Actions;->context:Landroid/content/Context;
    invoke-static {v0, p1}, Luz/flow/jarvis/NativeDrafts;->handle(Landroid/content/Context;Lorg/json/JSONObject;)Z
    move-result v0
    if-eqz v0, :jess_original_action
    const/4 v0, 0x0
    return-object v0
    :jess_original_action
"""
        return body[:pos] + hook + body[pos:]
    actions_path.write_text(method(actions, "run(Lorg/json/JSONObject;", action), encoding="utf-8")
    # Both replacements have matching public descriptors, compiled from maintained sources.
    for directory in [decoded / "smali", decoded / "smali_classes2"]:
        for relative in ["uz/flow/jarvis/Overlay*.smali", "uz/flow/jarvis/ui/AssistantUi*.smali"]:
            for path in directory.glob(relative): path.unlink()
    manifest_path = decoded / "AndroidManifest.xml"
    manifest = manifest_path.read_text(encoding="utf-8").replace('package="uz.flow.jes"', 'package="uz.flow.jes.preview"')
    manifest = manifest.replace('uz.flow.jes.androidx-startup', 'uz.flow.jes.preview.androidx-startup')
    manifest = manifest.replace('uz.flow.jes.DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION','uz.flow.jes.preview.DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION')
    manifest = once(manifest,'    <queries>','    <queries>\n        <package android:name="com.radolyn.ayugram"/>')
    manifest_path.write_text(manifest, encoding="utf-8")
    strings=decoded/"res/values/strings.xml"
    strings.write_text(re.sub(r'(<string name="app_name">).*?(</string>)',r'\1JES Preview\2',strings.read_text(encoding="utf-8")),encoding="utf-8")
    yml_path = decoded / "apktool.yml"
    yml_path.write_text(yml_path.read_text().replace('versionCode: 43', 'versionCode: 44').replace('versionName: 2.27', 'versionName: 2.28-preview'), encoding="utf-8")
    # Dedicated service access is needed to edit the requested native drafts.
    access_path = decoded / "res/xml/accessibility.xml"
    access = access_path.read_text().replace('canRetrieveWindowContent="false"', 'canRetrieveWindowContent="true"')
    access = access.replace('accessibilityFlags="flagDefault"', 'accessibilityFlags="flagDefault|flagReportViewIds|flagRetrieveInteractiveWindows"')
    access_path.write_text(access, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-apk", type=Path, default=REPO / ".tmp/jess-android-recovery/JES-2.27.apk")
    parser.add_argument("--tools", type=Path, default=REPO / ".tmp/jess-build-tools")
    parser.add_argument("--java", type=Path, default=REPO / ".tmp/jess-build-tools/jdk/jdk-21.0.12.1+1/bin/java.exe")
    args = parser.parse_args()
    if hashlib.sha256(args.base_apk.read_bytes()).hexdigest() != BASE_SHA256:
        raise ValueError("Base APK checksum mismatch")
    build = ROOT / "build"; build.mkdir(exist_ok=True)
    decoded = build / "decoded"
    if decoded.exists():
        if not decoded.resolve().is_relative_to(build.resolve()): raise ValueError("Unsafe build directory")
        shutil.rmtree(decoded)
    run(args.java, "-jar", args.tools / "apktool.jar", "d", args.base_apk, "-o", decoded)
    patch(decoded,args.tools)
    android = args.tools / "platform/android-36/android.jar"
    sdk = args.tools / "build-tools/android-16"
    kotlin = args.tools / "kotlin-stdlib.jar"
    onnx = args.tools / "onnxruntime.jar"
    stubs = build / "stubs"; classes = build / "classes"
    for folder in [stubs, classes]:
        if folder.exists():
            if not folder.resolve().is_relative_to(build.resolve()): raise ValueError("Unsafe output path")
            shutil.rmtree(folder)
        folder.mkdir()
    run(args.java, "-jar", args.tools / "ecj.jar", "-8", "-encoding", "UTF-8", "-cp", android, "-d", stubs, *ROOT.glob("stubs/**/*.java"))
    run(args.java, "-jar", args.tools / "ecj.jar", "-8", "-encoding", "UTF-8", "-cp", os.pathsep.join(map(str,[android,kotlin,onnx,stubs])), "-d", classes, *ROOT.glob("src/**/*.java"))
    dex = build / "additions.zip"
    run(args.java, "-cp", sdk / "lib/d8.jar", "com.android.tools.r8.D8", "--min-api", "26", "--lib", android, "--classpath", kotlin, "--classpath", onnx, "--classpath", stubs, "--output", dex, *classes.rglob("*.class"))
    unsigned = build / "unsigned.apk"
    run(args.java, "-jar", args.tools / "apktool.jar", "b", decoded, "-o", unsigned)
    with zipfile.ZipFile(dex) as source, zipfile.ZipFile(unsigned, "a") as target:
        target.writestr("classes3.dex", source.read("classes.dex"))
    aligned = build / "aligned.apk"
    run(sdk / "zipalign.exe", "-P", "16", "-f", "4", unsigned, aligned)
    local = ROOT / ".local"; local.mkdir(exist_ok=True)
    key = local / "preview.p12"
    if not key.exists():
        run(args.java.parent / "keytool.exe", "-genkeypair", "-keystore", key, "-storetype", "PKCS12", "-alias", "jess-preview", "-keyalg", "RSA", "-keysize", "3072", "-validity", "10000", "-dname", "CN=Jess Preview", "-storepass", "jess-local-preview", "-keypass", "jess-local-preview")
    dist = ROOT / "dist"; dist.mkdir(exist_ok=True)
    apk = dist / "JES-2.28-preview.apk"
    run(args.java, "-jar", sdk / "lib/apksigner.jar", "sign", "--ks", key, "--ks-pass", "pass:jess-local-preview", "--out", apk, aligned)
    run(args.java, "-jar", sdk / "lib/apksigner.jar", "verify", "--verbose", apk)
    print("APK:", apk, "SHA256:", hashlib.sha256(apk.read_bytes()).hexdigest())


if __name__ == "__main__": main()
