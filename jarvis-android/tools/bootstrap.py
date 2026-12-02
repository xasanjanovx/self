"""Download pinned Windows build tools; validate every archive before extracting."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import urllib.request
import zipfile

DEST=Path(__file__).resolve().parents[2]/".tmp/jess-build-tools"
ITEMS=[
 ("apktool.jar","https://github.com/iBotPeaches/Apktool/releases/download/v3.0.3/apktool_3.0.3.jar","sha256","dbf930b076c6b9be08d57c449cacefc3bdd6b71ebd59b3066fc0e1f5b14f9423",None),
 ("ecj.jar","https://repo.maven.apache.org/maven2/org/eclipse/jdt/ecj/3.40.0/ecj-3.40.0.jar","sha256","05cc22a24e7982970f63a405fc6c820bc80b806f27f3c5a6236fc475f8f7152b",None),
 ("kotlin-stdlib.jar","https://repo.maven.apache.org/maven2/org/jetbrains/kotlin/kotlin-stdlib/2.2.0/kotlin-stdlib-2.2.0.jar","sha256","65d12d85a3b865c160db9147851712a64b10dadd68b22eea22a95bf8a8670dca",None),
 ("jdk.zip","https://github.com/adoptium/temurin21-binaries/releases/download/jdk-21.0.12.1%2B1/OpenJDK21U-jdk_x64_windows_hotspot_21.0.12.1_1.zip","sha256","f9d6e191ab098c0d416e7d588a24420a8621cd2f4720dab2459b8b7b2d2d8b4e","jdk"),
 ("platform.zip","https://dl.google.com/android/repository/platform-36_r02.zip","sha1","2c1a80dd4d9f7d0e6dd336ec603d9b5c55a6f576","platform"),
 ("build-tools.zip","https://dl.google.com/android/repository/build-tools_r36_windows.zip","sha1","f16ccffd34de8790dede813a6c7d8e2c11a27b50","build-tools"),
 ("platform-tools.zip","https://dl.google.com/android/repository/platform-tools_r37.0.1-win.zip","sha1","e03e78b1d80b396f1c3358e31251cb31740e1110","platform-tools"),
 ("onnx.aar","https://repo.maven.apache.org/maven2/com/microsoft/onnxruntime/onnxruntime-android/1.22.0/onnxruntime-android-1.22.0.aar","sha256","04a4617a9c797cf49225595e45b5546081cb34c86ac817581141577d3b7dbfe2",None),
 ("silero_vad.onnx","https://raw.githubusercontent.com/snakers4/silero-vad/bfdc0193023f121ea5b3cc7b176dbed570a68a59/src/silero_vad/data/silero_vad.onnx","sha256","1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3",None),
]


def download(item):
    name,url,algorithm,digest,extract=item
    path=DEST/name
    if not path.exists():
        temp=path.with_suffix(path.suffix+".part")
        request=urllib.request.Request(url,headers={"User-Agent":"Jess-build/1.0"})
        with urllib.request.urlopen(request,timeout=90) as source,temp.open("wb") as target:
            while chunk:=source.read(1024*1024): target.write(chunk)
        temp.replace(path)
    if hashlib.new(algorithm,path.read_bytes()).hexdigest()!=digest:
        raise ValueError("Checksum mismatch: "+str(path))
    if extract:
        folder=DEST/extract
        with zipfile.ZipFile(path) as archive:
            for entry in archive.infolist():
                if not (folder/entry.filename).resolve().is_relative_to(folder.resolve()): raise ValueError("Unsafe ZIP entry")
            archive.extractall(folder)
    if name=="onnx.aar":
        with zipfile.ZipFile(path) as archive: (DEST/"onnxruntime.jar").write_bytes(archive.read("classes.jar"))
    print("Verified",name,flush=True)


if __name__=="__main__":
    DEST.mkdir(parents=True,exist_ok=True)
    with ThreadPoolExecutor(max_workers=4) as pool:list(pool.map(download,ITEMS))
